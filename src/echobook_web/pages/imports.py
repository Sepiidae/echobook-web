"""Import: bring books, and reading progress, in from another library server.

- `/import` lists your connections: when each last synced, its last error, live progress of the
  running import (from the jobs event stream), and Sync now, Full re-sync, Edit and Delete.
- `/import/new` is the wizard: source → where it is → sign-in → target library → test →
  preview (libraries, user mapping, what would happen to each book) → review mode → start.
- `/import/{id}` is one connection: its status and settings, and the records of what became of
  each of the source's books (linking the imported book, and its review item).
- `/import/{id}/edit` is the wizard again, for a saved connection.

Everything is driven by the server's `GET /imports/kinds`: a kind the server adds shows up
without a change here. Folder imports are for administrators (the server says which kinds are).

Credentials are typed into password fields and sent once, when the connection is saved; then the
fields are emptied. They are never shown again (a saved one is a "saved" badge), never put in
NiceGUI storage and never logged: the API layer holds them as `SecretStr`. Changing the address
drops every saved credential on the server, so the wizard asks for them again.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from fastapi.responses import RedirectResponse
from nicegui import ui
from nicegui.client import Client
from pydantic import SecretStr

from ..api import ApiError, EchoBookApi, Job, ServerEvent, SignInRequired, User
from ..config import Settings
from ..events import EventFeed
from ..importing import (
    RECORD_STATUSES,
    Connection,
    ImportKind,
    ImportsApi,
    Preview,
    RecordStatus,
    RepoRule,
    TestResult,
)
from ..shell import (
    Page,
    confirm,
    fetch,
    human_bytes,
    icon_button,
    notify_error,
    shell,
    to_sign_in,
    toolbar,
)
from .jobs import LiveStatus, follow, progress_bar, status_chip, when

GUIDE_URL = "https://github.com/Sepiidae/echobook/blob/main/docs/guide/importing.md"

# Known kinds get their own icon; a kind the server adds later gets the generic one.
ICONS = {
    "audiobookshelf": "headphones",
    "calibre-server": "dns",
    "calibre-library": "folder",
    "kavita": "auto_stories",
    "komga": "collections_bookmark",
    "booklore": "menu_book",
    "storyteller": "record_voice_over",
    "jellyfin": "live_tv",
}
DEFAULT_ICON = "cloud_download"
LIBRARY_KINDS = {
    "book": "books",
    "ebook": "ebooks",
    "audiobook": "audiobooks",
    "podcast": "podcasts",
    "comic": "comics",
    "mixed": "books and audiobooks",
}
CREDENTIALS = {"token": "API token", "api_key": "API key", "password": "Password"}

# What importing would do to each book (the preview), and what it did (the records): words,
# icon and an explanation. The words and icon carry the meaning; no colour is needed.
VERDICTS: dict[str, tuple[str, str, str]] = {
    "new": ("New", "fiber_new", "will be imported"),
    "changed": ("Changed", "update", "changed on the source since the last import: imported again"),
    "unchanged": ("Unchanged", "check", "already imported and unchanged: skipped"),
    "pending": ("Waiting", "hourglass_top", "imported before and still waiting in Review"),
    "duplicate": ("Already here", "content_copy", "this library already has it: skipped"),
    "rejected": ("Rejected", "block", "rejected in Review before: skipped"),
    "removed": ("Removed", "delete", "deleted from the library: not imported again"),
    "no_files": ("No files", "report", "the source has no book files for it: skipped"),
}
RECORDS: dict[str, tuple[str, str]] = {
    "queued": ("Queued or in Review", "hourglass_top"),
    "imported": ("Imported", "check_circle"),
    "duplicate": ("Already here", "content_copy"),
    "rejected": ("Rejected", "block"),
    "failed": ("Failed", "error"),
}

# The wizard's steps: (key, title, help shown on the step).
STEPS: list[tuple[str, str, str]] = [
    (
        "source",
        "Source",
        "Choose the kind of server (or folder) your books are in now. Nothing is copied until "
        "you start the import, and the source is never changed: EchoBook only reads from it.",
    ),
    (
        "location",
        "Where",
        "The address you open the source at in a browser, such as http://books.home.arpa:13378. "
        "EchoBook connects to it from the EchoBook server, so the address must work from there. "
        "Addresses on this server itself (localhost) are refused for safety.",
    ),
    (
        "credentials",
        "Sign-in",
        "How EchoBook signs in to the source. Credentials are stored encrypted on the EchoBook "
        "server and are never shown again, not even to you. To import everyone's reading "
        "progress, use an administrator's credentials on the source.",
    ),
    (
        "repo",
        "Library",
        "The EchoBook library the books go into. Only libraries you manage are listed.",
    ),
    (
        "test",
        "Test",
        "Saves the connection and signs in to the source, to check the address and credentials. "
        "Nothing is imported yet.",
    ),
    (
        "preview",
        "Preview",
        "What an import would do, without doing it: pick the source's libraries, match its users "
        "to EchoBook users so their reading progress comes along, and see what would happen to "
        "the first books.",
    ),
    (
        "start",
        "Start",
        "Imported books go through Review, like uploads, unless the library approves new books "
        "automatically. The import runs in the background: follow it here or on the Jobs page, "
        "and run it again later to bring in what changed.",
    ),
]
STEP_KEYS = [key for key, _, _ in STEPS]

EXPLAINER = (
    "Bring books in from another library server, such as Audiobookshelf, Calibre, Kavita or "
    "Komga. Imported books go through Review, like uploads, unless the library approves new books "
    "automatically. Reading and listening progress comes along where the source has it, for the "
    "users you match. The source is only read, never changed, and running an import again brings "
    "in only what changed."
)


# -- pure helpers (tested directly) ------------------------------------------------------------


def kind_icon(kind: str) -> str:
    return ICONS.get(kind, DEFAULT_ICON)


def credential_label(name: str) -> str:
    return CREDENTIALS.get(name, name.replace("_", " ").capitalize())


def _field_words(name: str) -> str:
    return "a username" if name == "username" else f"the {credential_label(name)}"


def needs_text(kind: ImportKind) -> str:
    """What the kind needs to sign in, in words."""
    if not kind.credentials and not kind.username:
        return "This source needs no sign-in."
    parts = [" or ".join(_field_words(o) for o in options) for options in kind.required]
    text = f"Needs {'; and '.join(parts)}." if parts else "Sign-in is optional."
    if "password" in kind.credentials and kind.username:
        text += " A password goes with a username."
    return text


def missing(kind: ImportKind, given: set[str]) -> list[str]:
    """The required groups none of whose fields is in `given`, in words."""
    gaps = [
        " or ".join(credential_label(o) if o != "username" else "Username" for o in options)
        for options in kind.required
        if not any(o in given for o in options)
    ]
    if "password" in given and kind.username and "username" not in given:
        gaps.append("Username (a password goes with one)")
    return gaps


def url_problem(url: str) -> str | None:
    """Why an address won't do, or None."""
    text = url.strip()
    if not text:
        return "Enter the source's address"
    try:
        parts = urlsplit(text)
    except ValueError:
        return "That isn't an address"
    if parts.scheme not in ("http", "https"):
        return "Start the address with http:// or https://"
    if not parts.hostname:
        return "The address needs a server name"
    if parts.username or parts.password:
        return "Leave the sign-in out of the address: enter it on the next step"
    if parts.query or parts.fragment:
        return "The address takes no ? or # part"
    return None


def same_place(a: str | None, b: str | None) -> bool:
    return (a or "").strip().rstrip("/") == (b or "").strip().rstrip("/")


def verdict_chip(status: str, count: int | None = None) -> ui.chip:
    words, icon, explain = VERDICTS.get(status, (status.replace("_", " ").capitalize(), "help", ""))
    text = f"{words}: {count}" if count is not None else words
    chip = ui.chip(text, icon=icon, color=None).props("dense square").classes("eb-chip")
    chip.props(f'aria-label="{text}"')
    if explain:
        with chip:
            ui.tooltip(explain)
    return chip


def record_chip(status: str) -> ui.chip:
    words, icon = RECORDS.get(status, (status.capitalize(), "help"))
    return (
        ui.chip(words, icon=icon, color=None)
        .props(f'dense square aria-label="Status: {words}"')
        .classes("eb-chip")
    )


def help_link() -> ui.link:
    link = ui.link("Import guide", GUIDE_URL, new_tab=True).mark("import-help")
    link.props('aria-label="Import guide (opens in a new tab)"')
    return link


def review_words(auto_approve: bool | None, repo: RepoRule | None) -> str:
    if auto_approve is False:
        return "Every imported book waits in Review."
    if auto_approve is True:
        return "Imported books are approved automatically."
    if repo is not None and repo.auto_approve:
        return f"{repo.name} approves new books automatically, so imported books skip Review."
    return "Imported books wait in Review, as the library asks."


# -- shared state ------------------------------------------------------------------------------


@dataclass
class Context:
    """What the import pages need from the signed-in session."""

    api: EchoBookApi
    imports: ImportsApi
    me: User
    kinds: dict[str, ImportKind]
    repos: dict[uuid.UUID, RepoRule]

    @property
    def managed(self) -> dict[uuid.UUID, RepoRule]:
        return {k: r for k, r in self.repos.items() if r.my_permission == "manage"}

    def kind_label(self, kind: str) -> str:
        found = self.kinds.get(kind)
        return found.label if found else kind

    def repo_name(self, repo_id: uuid.UUID) -> str:
        repo = self.repos.get(repo_id)
        return repo.name if repo else "a library you can't see"


async def load_context(page: Page) -> Context | None:
    imports = ImportsApi(page.api)
    kinds = await fetch(imports.kinds())
    repos = await fetch(imports.repos())
    if kinds is None or repos is None:
        return None
    return Context(
        page.api,
        imports,
        page.me,
        {k.kind: k for k in kinds},
        {r.id: r for r in repos},
    )


# -- a connection, with its last import's progress ---------------------------------------------


class ConnectionCard:
    """One connection, redrawn when it or its import job changes."""

    def __init__(
        self,
        ctx: Context,
        connection: Connection,
        job: Job | None,
        *,
        removed: Callable[[uuid.UUID], None],
        link: bool,
    ) -> None:
        self.ctx = ctx
        self.connection = connection
        self.job = job
        self.removed = removed
        self.link = link
        self.card = ui.card().classes("w-full").mark(f"connection-{connection.id}")
        self.card.props(f'role="article" aria-label="{connection.name.replace(chr(34), "")}"')
        self.draw()

    def update(self, connection: Connection | None = None, job: Job | None = None) -> None:
        if connection is not None:
            self.connection = connection
        if job is not None:
            self.job = job
        self.card.clear()
        self.draw()

    @property
    def running(self) -> bool:
        return self.job is not None and not self.job.finished

    def draw(self) -> None:
        c = self.connection
        with self.card:
            with ui.row().classes("w-full items-center gap-2 no-wrap"):
                ui.icon(kind_icon(c.kind), size="28px").props('aria-hidden="true"')
                with ui.column().classes("gap-0 col"):
                    if self.link:
                        ui.link(c.name, f"/import/{c.id}").classes("text-subtitle1 eb-ellipsis")
                    else:
                        ui.label(c.name).classes("text-subtitle1 eb-ellipsis")
                    ui.label(
                        f"{self.ctx.kind_label(c.kind)} → {self.ctx.repo_name(c.repo_id)}"
                    ).classes("text-caption")
                icon_button("edit", f"Edit {c.name}", self.edit).mark(f"edit-{c.id}")
                icon_button("delete", f"Delete {c.name}", self.delete, color="negative").mark(
                    f"delete-{c.id}"
                )
            with ui.row().classes("items-center gap-1"):
                for name in c.credentials:
                    ui.chip(f"{credential_label(name)} saved", icon="lock", color=None).props(
                        "dense square"
                    ).classes("eb-chip").mark(f"saved-{name}")
            synced = f"Last synced {when(c.last_synced_at)}" if c.last_synced_at else "Never synced"
            ui.label(synced).classes("text-body2").mark("last-synced")
            if c.last_error:
                with ui.row().classes("items-center gap-1 no-wrap").mark("last-error"):
                    ui.icon("error", color="negative").props('aria-hidden="true"')
                    ui.label(f"Last error: {c.last_error}").classes("text-body2")
            if self.job is not None:
                job = self.job
                with ui.row().classes("w-full items-center gap-2").mark("import-job"):
                    ui.label("Import").classes("text-body2")
                    status_chip(job.status)
                    ui.link("Job details", f"/jobs/{job.id}").props(
                        f'aria-label="Job details for {c.name.replace(chr(34), "")}"'
                    )
                if not job.finished or job.progress:
                    progress_bar(job.progress, f"Import from {c.name}")
                if job.message:
                    ui.label(job.message).classes("text-caption").props('aria-live="polite"')
            with ui.row().classes("items-center gap-2"):
                sync = ui.button("Sync now", icon="sync", on_click=lambda: self.sync(False))
                sync.mark(f"sync-{c.id}").props("no-caps")
                full = ui.button("Full re-sync", icon="sync_alt", on_click=lambda: self.sync(True))
                full.mark(f"full-sync-{c.id}").props("outline no-caps")
                if self.running:
                    for button in (sync, full):
                        button.disable()
                        button.props('aria-disabled="true"')
                if self.link:
                    ui.link("Records", f"/import/{c.id}?tab=records").mark(f"records-{c.id}")

    def edit(self) -> None:
        ui.navigate.to(f"/import/{self.connection.id}/edit")

    async def sync(self, full: bool) -> None:
        c = self.connection
        with self.card:
            if full and not await confirm(
                f"Look at every book in {c.name} again, not only those changed since the last "
                "import? Books already imported aren't imported twice.",
                "Re-sync everything",
            ):
                return
            try:
                started = await self.ctx.imports.sync(c.id, full=full)
            except SignInRequired:
                to_sign_in()
                return
            except ApiError as exc:
                if exc.status == 409:
                    ui.notify(
                        "An import from this connection is already running: wait for it, or "
                        "cancel it on the Jobs page.",
                        type="warning",
                        multi_line=True,
                    )
                else:
                    notify_error(exc)
                return
            ui.notify(f"{c.name}: import queued", type="positive")
            self.update(started.connection, started.job)

    async def delete(self) -> None:
        c = self.connection
        with self.card:
            if not await confirm(
                f"Delete the connection {c.name}? The books it imported stay in the library.",
                "Delete",
            ):
                return
            try:
                await self.ctx.imports.delete(c.id)
            except SignInRequired:
                to_sign_in()
                return
            except ApiError as exc:
                if exc.status == 409:
                    ui.notify(
                        "This connection is importing right now: wait for it to finish, or "
                        "cancel it on the Jobs page, then delete it.",
                        type="warning",
                        multi_line=True,
                    )
                else:
                    notify_error(exc)
                return
            ui.notify(f"Deleted {c.name}", type="positive")
        self.removed(c.id)


async def latest_jobs(api: EchoBookApi, connections: list[Connection]) -> dict[uuid.UUID, Job]:
    """Each connection's last import job, where it still exists."""
    jobs: dict[uuid.UUID, Job] = {}
    for connection in connections:
        if connection.last_job_id is None:
            continue
        try:
            jobs[connection.id] = await api.job(connection.last_job_id)
        except SignInRequired:
            raise
        except ApiError:
            continue
    return jobs


def follow_jobs(
    client: Client,
    ctx: Context,
    cards: dict[uuid.UUID, ConnectionCard],
    area: ui.element,
    finished: Callable[[], Awaitable[None]] | None = None,
) -> LiveStatus:
    """Keep the cards' import progress live from the jobs event stream; when an import
    finishes, read its connection again (last synced, last error), then call `finished`."""
    live = LiveStatus()

    async def on_event(event: ServerEvent) -> None:
        job = Job.model_validate_json(event.data)
        for card in list(cards.values()):
            if card.connection.last_job_id != job.id:
                continue
            was_running = card.running
            with area:
                card.update(job=job)
                if was_running and job.finished:
                    fresh = await fetch(ctx.imports.connection(card.connection.id))
                    if fresh is not None:
                        card.update(connection=fresh)
                    if finished is not None:
                        await finished()

    async def on_open(reconnected: bool) -> None:
        live.set("Live", "sensors")
        if reconnected:  # the stream only sends what changed after it connected
            found = await latest_jobs(ctx.api, [c.connection for c in cards.values()])
            with area:
                for key, job in found.items():
                    if key in cards:
                        cards[key].update(job=job)

    def on_error(exc: ApiError) -> None:
        live.set(f"Reconnecting… ({exc.message})", "sync_problem")

    def on_end(exc: ApiError | None) -> None:
        live.set("Live updates stopped", "sync_disabled")
        with area:
            if isinstance(exc, SignInRequired):
                to_sign_in()
            elif exc is not None:
                notify_error(exc)

    feed = EventFeed(
        ctx.api.job_events, on_event, on_open=on_open, on_error=on_error, on_end=on_end
    )
    follow(client, feed)
    return live


# -- the wizard --------------------------------------------------------------------------------


@dataclass
class WizardState:
    kind: ImportKind | None = None
    connection: Connection | None = None
    test: TestResult | None = None
    preview: Preview | None = None
    step: int = 0
    # Choices on the preview step: library ids, and source user id -> EchoBook user id or "".
    libraries: dict[str, bool] = field(default_factory=dict)
    user_map: dict[str, str] = field(default_factory=dict)


class Wizard:
    def __init__(self, ctx: Context, connection: Connection | None, people: dict[str, str]) -> None:
        self.ctx = ctx
        self.people = people  # EchoBook users the source's users may be matched to
        self.s = WizardState(connection=connection)
        self.editing = connection is not None
        if connection is not None:
            self.s.kind = ctx.kinds.get(connection.kind)
            self.s.step = STEP_KEYS.index("location")
        self.kinds = [k for k in ctx.kinds.values() if ctx.me.is_admin or not k.admin_only]
        self.admin_kinds = [k for k in ctx.kinds.values() if k.admin_only]
        self.build()

    # -- frame ---------------------------------------------------------------------------------

    def build(self) -> None:
        with ui.column().classes("w-full gap-3") as self.area:
            with (
                ui.element("ol")
                .classes("eb-steps row gap-1 q-pl-none q-my-none")
                .props('aria-label="Steps"')
            ):
                self.step_chips = []
                for index, (_, title, _) in enumerate(STEPS):
                    with ui.element("li").classes("eb-step-item").style("list-style: none"):
                        chip = ui.chip(f"{index + 1}. {title}", color=None).props("dense square")
                        chip.classes("eb-chip")
                        self.step_chips.append(chip)
            self.heading = ui.label().classes("text-h6")
            self.heading.props('role="heading" aria-level="2" aria-live="polite"')
            self.heading.mark("step-heading")
            with ui.row().classes("w-full items-start no-wrap gap-2"):
                ui.icon("help_outline").props('aria-hidden="true"')
                with ui.column().classes("gap-1 col"):
                    self.help = ui.label().classes("text-body2").mark("step-help")
                    help_link()
            self.panels: dict[str, ui.column] = {}
            for key in STEP_KEYS:
                with ui.column().classes("w-full gap-3") as panel:
                    self.panels[key] = panel
            with self.panels["source"]:
                self.source_step()
            with self.panels["location"]:
                self.location_step()
            with self.panels["credentials"]:
                self.credentials_step()
            with self.panels["repo"]:
                self.repo_step()
            with self.panels["test"]:
                self.test_step()
            with self.panels["preview"]:
                self.preview_step()
            with self.panels["start"]:
                self.start_step()
            with ui.row().classes("w-full items-center gap-2"):
                self.back_button = ui.button("Back", icon="arrow_back", on_click=self.back)
                self.back_button.props("flat no-caps").mark("wizard-back")
                ui.space()
                self.next_button = ui.button("Next", on_click=self.next)
                self.next_button.props('no-caps icon-right="arrow_forward"').mark("wizard-next")
        self.show()

    @property
    def key(self) -> str:
        return STEP_KEYS[self.s.step]

    def show(self) -> None:
        key, title, text = STEPS[self.s.step]
        for index, chip in enumerate(self.step_chips):
            current = index == self.s.step
            chip.classes(add="eb-on" if current else "", remove="" if current else "eb-on")
            chip.props(f'aria-current="{"step" if current else "false"}"')
        self.heading.text = f"Step {self.s.step + 1} of {len(STEPS)}: {title}"
        self.help.text = text
        for name, panel in self.panels.items():
            panel.set_visibility(name == key)
        first = STEP_KEYS.index("location") if self.editing else 0
        self.back_button.set_visibility(self.s.step > first)
        self.next_button.set_visibility(key not in ("start",))

    def go(self, key: str) -> None:
        self.s.step = STEP_KEYS.index(key)
        self.show()

    async def back(self) -> None:
        if self.s.step > 0:
            self.s.step -= 1
            self.show()

    async def next(self) -> None:
        problem = self.check(self.key)
        if problem:
            ui.notify(problem, type="warning", multi_line=True)
            return
        self.s.step += 1
        self.show()
        if self.key == "preview" and self.s.preview is None:
            await self.load_preview()
        if self.key == "start":
            self.start_view.refresh()

    def check(self, key: str) -> str | None:
        """Why the wizard can't leave this step, or None."""
        kind = self.s.kind
        if key == "source":
            return None if kind else "Choose a source"
        if kind is None:
            return "Choose a source"
        if key == "location":
            if not str(self.name.value or "").strip():
                return "Give the connection a name"
            if kind.url:
                return url_problem(str(self.url.value or ""))
            return None if str(self.path.value or "").strip() else "Enter the folder"
        if key == "credentials":
            gaps = missing(kind, self.given())
            return f"Still needed: {', '.join(gaps)}" if gaps else None
        if key == "repo":
            return None if self.repo.value else "Choose the library to import into"
        if key == "test" and (self.s.test is None or not self.s.test.ok):
            return "Test the connection first: it has to work before the preview"
        return None

    # -- step 1: the source --------------------------------------------------------------------

    def source_step(self) -> None:
        self.source_view()

    @ui.refreshable_method
    def source_view(self) -> None:
        if self.editing and self.s.kind is not None:
            ui.label(f"Source: {self.s.kind.label} (a saved connection keeps its kind)")
            return
        with (
            ui.element("div")
            .classes("w-full")
            .style(
                "display: grid; gap: 12px; "
                "grid-template-columns: repeat(auto-fill, minmax(220px, 1fr))"
            )
            .props('role="group" aria-label="Sources"')
        ):
            for kind in self.kinds:
                chosen = self.s.kind is not None and self.s.kind.kind == kind.kind
                button = ui.button(on_click=lambda k=kind: self.choose(k)).props(
                    f'no-caps align="left" aria-pressed="{str(chosen).lower()}"'
                    + (" unelevated" if chosen else " outline")
                )
                button.classes("eb-kind w-full").mark(f"kind-{kind.kind}")
                with button, ui.row().classes("items-center no-wrap gap-3"):
                    ui.icon(kind_icon(kind.kind), size="28px").props('aria-hidden="true"')
                    with ui.column().classes("gap-0 items-start"):
                        ui.label(kind.label).classes("text-subtitle1")
                        ui.label(
                            "A folder on the EchoBook server" if not kind.url else "A server"
                        ).classes("text-caption")
        if not self.ctx.me.is_admin and self.admin_kinds:
            names = ", ".join(k.label for k in self.admin_kinds)
            ui.label(
                f"Importing from a folder on the EchoBook server ({names}) is for administrators."
            ).classes("text-caption").mark("admin-only-note")

    def choose(self, kind: ImportKind) -> None:
        self.s.kind = kind
        self.s.test = None
        self.s.preview = None
        if not str(self.name.value or "").strip() or self.name.value in {
            k.label for k in self.ctx.kinds.values()
        }:
            self.name.value = kind.label
        self.source_view.refresh()
        self.kind_fields()
        self.credential_fields.refresh()
        self.s.step = STEP_KEYS.index("location")
        self.show()

    # -- step 2: where it is -------------------------------------------------------------------

    def location_step(self) -> None:
        c = self.s.connection
        self.name = (
            ui.input("Connection name", value=c.name if c else "")
            .props("maxlength=128")
            .classes("w-full")
            .mark("import-name")
        )
        self.url = ui.input("Address (URL)", value=(c.config.url or "") if c else "")
        self.url.props("type=url autocomplete=off inputmode=url").classes("w-full")
        self.url.mark("import-url")
        self.path = ui.input(
            "Folder on the EchoBook server", value=(c.config.path or "") if c else ""
        )
        self.path.classes("w-full").mark("import-path")
        self.username = ui.input("Username", value=(c.config.username or "") if c else "")
        self.username.props("autocomplete=off").classes("w-full").mark("import-username")
        self.moved = (
            ui.label(
                "You changed the address: the saved credentials will be removed, so enter "
                "them again on the next step."
            )
            .classes("text-body2")
            .mark("address-changed")
        )
        self.folder_note = ui.label(
            "The folder must be inside one of the folders the server administrator allows for "
            "imports (ECHOBOOK_IMPORT_ROOTS), as the EchoBook server sees it."
        ).classes("text-caption")
        for element in (self.url, self.path):
            element.on_value_change(self.location_changed)
        self.kind_fields()

    def kind_fields(self) -> None:
        """Show the fields this kind takes."""
        kind = self.s.kind
        self.url.set_visibility(bool(kind and kind.url))
        self.path.set_visibility(bool(kind and not kind.url))
        self.folder_note.set_visibility(bool(kind and not kind.url))
        self.username.set_visibility(bool(kind and kind.username))
        self.location_changed()

    def address_changed(self) -> bool:
        c = self.s.connection
        if c is None or self.s.kind is None:
            return False
        if self.s.kind.url:
            return not same_place(str(self.url.value or ""), c.config.url)
        return not same_place(str(self.path.value or ""), c.config.path)

    def location_changed(self) -> None:
        self.s.test = None
        moved = self.address_changed()
        self.moved.set_visibility(moved)
        if hasattr(self, "saved_row") and moved != getattr(self, "was_moved", False):
            self.credential_fields.refresh()
        self.was_moved = moved

    # -- step 3: credentials -------------------------------------------------------------------

    def credentials_step(self) -> None:
        self.secrets: dict[str, ui.input] = {}
        self.credential_fields()

    @ui.refreshable_method
    def credential_fields(self) -> None:
        kind = self.s.kind
        old = {name: str(field.value or "") for name, field in self.secrets.items()}
        self.secrets = {}
        if kind is None:
            self.saved_row = ui.row()
            return
        ui.label(needs_text(kind)).classes("text-body2").mark("needs")
        saved = self.saved()
        moved = self.address_changed()
        with ui.row().classes("items-center gap-1") as self.saved_row:
            c = self.s.connection
            for name in c.credentials if c else []:
                if moved:
                    ui.chip(
                        f"{credential_label(name)}: enter again", icon="lock_open", color=None
                    ).props("dense square").classes("eb-chip").mark(f"reenter-{name}")
                else:
                    ui.chip(f"{credential_label(name)} saved", icon="lock", color=None).props(
                        "dense square"
                    ).classes("eb-chip").mark(f"saved-{name}")
        for name in kind.credentials:
            hint = "Saved. Leave empty to keep it." if name in saved else ""
            box = (
                ui.input(credential_label(name), password=True, password_toggle_button=True)
                .props("autocomplete=new-password spellcheck=false")
                .classes("w-full")
                .mark(f"cred-{name}")
            )
            box.value = old.get(name, "")
            if hint:
                box.props(f'hint="{hint}"')
            self.secrets[name] = box
        if not kind.credentials:
            ui.label("Nothing to enter here: continue.").classes("text-caption")

    def saved(self) -> set[str]:
        """Credentials the server has and will keep (none, once the address changes)."""
        c = self.s.connection
        if c is None or self.address_changed():
            return set()
        return set(c.credentials)

    def typed(self) -> dict[str, SecretStr | None]:
        return {
            name: SecretStr(str(box.value))
            for name, box in self.secrets.items()
            if str(box.value or "").strip()
        }

    def given(self) -> set[str]:
        given = set(self.typed()) | self.saved()
        if str(self.username.value or "").strip():
            given.add("username")
        return given

    # -- step 4: the library -------------------------------------------------------------------

    def repo_step(self) -> None:
        managed = self.ctx.managed
        options = {str(key): repo.name for key, repo in managed.items()}
        c = self.s.connection
        value = str(c.repo_id) if c and str(c.repo_id) in options else None
        if value is None and len(options) == 1:
            value = next(iter(options))
        self.repo = ui.select(options, value=value, label="Import into").classes("w-full")
        self.repo.mark("repo-select")
        if not managed:
            with ui.row().classes("items-center gap-1").mark("no-repos"):
                ui.icon("info").props('aria-hidden="true"')
                ui.label("You don't manage any library yet.")
                ui.link("Create one", "/repos")
        self.repo_note = ui.label().classes("text-body2").mark("repo-rule")
        self.repo.on_value_change(self.repo_changed)
        self.repo_changed()

    def chosen_repo(self) -> RepoRule | None:
        try:
            return self.ctx.repos.get(uuid.UUID(str(self.repo.value)))
        except ValueError:
            return None

    def repo_changed(self) -> None:
        repo = self.chosen_repo()
        text = ""
        if repo is not None:
            text = (
                f"{repo.name} approves new books automatically."
                if repo.auto_approve
                else f"{repo.name} sends new books to Review."
            )
            c = self.s.connection
            if c is not None and c.repo_id != repo.id:
                text += (
                    " Moving the connection to another library starts its import records afresh."
                )
        self.repo_note.text = text
        self.s.preview = None

    # -- step 5: save and test -----------------------------------------------------------------

    def test_step(self) -> None:
        with ui.row().classes("items-center gap-2"):
            ui.button(
                "Save and test the connection", icon="cable", on_click=self.save_and_test
            ).props("no-caps").mark("save-test")
            self.testing = ui.spinner(size="md").props('aria-label="Testing"')
            self.testing.set_visibility(False)
        self.test_view()

    @ui.refreshable_method
    def test_view(self) -> None:
        result = self.s.test
        if result is None:
            return
        with (
            ui.column()
            .classes("gap-1")
            .props('role="status" aria-live="polite"')
            .mark("test-result")
        ):
            if result.ok:
                server = result.server
                with ui.row().classes("items-center gap-1 no-wrap"):
                    ui.icon("check_circle", color="positive").props('aria-hidden="true"')
                    ui.label("Connected.").classes("text-subtitle1")
                if server is not None:
                    parts = [server.name]
                    if server.version:
                        parts.append(f"version {server.version}")
                    if server.user:
                        parts.append(f"signed in as {server.user}")
                    ui.label(", ".join(parts)).classes("text-body2")
                    if not server.is_admin:
                        ui.label(
                            "These credentials aren't an administrator's on the source, so only "
                            "this account's books and reading progress can come over."
                        ).classes("text-caption")
            else:
                with ui.row().classes("items-center gap-1 no-wrap"):
                    ui.icon("error", color="negative").props('aria-hidden="true"')
                    ui.label(f"It didn't work: {result.error}").classes("text-body2")
                ui.label(
                    "Check the address and the credentials (go back to change them), then test "
                    "again."
                ).classes("text-caption")

    def settings(self) -> dict[str, Any]:
        kind = self.s.kind
        assert kind is not None
        config: dict[str, Any] = {}
        if kind.url:
            config["url"] = str(self.url.value or "").strip()
        else:
            config["path"] = str(self.path.value or "").strip()
        if kind.username:
            config["username"] = str(self.username.value or "").strip() or None
        return config

    async def save(self) -> bool:
        """Create the connection, or save the changes to it. Empties the credential fields."""
        kind = self.s.kind
        for key in ("source", "location", "credentials", "repo"):
            problem = self.check(key)
            if problem:
                ui.notify(problem, type="warning", multi_line=True)
                self.go(key)
                return False
        assert kind is not None
        repo_id = uuid.UUID(str(self.repo.value))
        name = str(self.name.value or "").strip()
        c = self.s.connection
        try:
            if c is None:
                saved = await self.ctx.imports.create(
                    name, kind.kind, repo_id, self.settings(), self.typed()
                )
            else:
                saved = await self.ctx.imports.update(
                    c.id,
                    name=name if name != c.name else None,
                    repo_id=repo_id if repo_id != c.repo_id else None,
                    config=self.settings(),
                    credentials=self.typed() or None,
                )
        except SignInRequired:
            to_sign_in()
            return False
        except ApiError as exc:
            notify_error(exc)
            return False
        finally:
            for box in self.secrets.values():
                box.value = ""  # sent (or refused): typed again if needed, never kept
        self.s.connection = saved
        self.moved.set_visibility(False)
        self.credential_fields.refresh()
        return True

    async def save_and_test(self) -> None:
        self.testing.set_visibility(True)
        try:
            if not await self.save():
                return
            assert self.s.connection is not None
            result = await fetch(self.ctx.imports.test(self.s.connection.id))
            self.s.test = result
            self.s.preview = None
            self.test_view.refresh()
        finally:
            self.testing.set_visibility(False)

    # -- step 6: preview -----------------------------------------------------------------------

    def preview_step(self) -> None:
        self.loading = ui.spinner(size="lg").props('aria-label="Loading the preview"')
        self.loading.set_visibility(False)
        self.preview_view()

    async def load_preview(self) -> None:
        c = self.s.connection
        if c is None:
            return
        self.preview_error = ""
        self.loading.set_visibility(True)
        try:
            preview = await self.ctx.imports.preview(c.id)
        except SignInRequired:
            to_sign_in()
            return
        except ApiError as exc:
            self.s.preview = None
            self.preview_error = exc.message
            self.preview_view.refresh()
            return
        finally:
            self.loading.set_visibility(False)
        self.s.preview = preview
        self.s.libraries = {lib.id: lib.selected for lib in preview.libraries}
        self.s.user_map = {
            u.id: str(u.mapped_to or u.suggested or "")
            if str(u.mapped_to or u.suggested or "") in self.people
            else ""
            for u in preview.users
        }
        self.preview_view.refresh()

    preview_error = ""

    @ui.refreshable_method
    def preview_view(self) -> None:
        if self.preview_error:
            with ui.column().classes("gap-2").props('role="alert"').mark("preview-error"):
                with ui.row().classes("items-center gap-1 no-wrap"):
                    ui.icon("cloud_off", color="negative").props('aria-hidden="true"')
                    ui.label(f"The source couldn't be reached: {self.preview_error}")
                with ui.row().classes("gap-2"):
                    ui.button("Try again", icon="refresh", on_click=self.load_preview).props(
                        "outline no-caps"
                    )
                    ui.button(
                        "Change the address or sign-in", on_click=lambda: self.go("location")
                    ).props("flat no-caps")
            return
        preview = self.s.preview
        if preview is None:
            return
        self.libraries_view(preview)
        self.users_view(preview)
        self.books_view(preview)

    def libraries_view(self, preview: Preview) -> None:
        with ui.card().classes("w-full"):
            ui.label("Libraries on the source").classes("text-subtitle1")
            if not preview.libraries:
                ui.label("This source has no separate libraries.").classes("text-caption")
                return
            ui.label(
                "Untick the ones to leave out. With every one ticked, libraries added to the "
                "source later are imported too."
            ).classes("text-caption")
            for lib in preview.libraries:

                def pick(e: Any, key: str = lib.id) -> None:
                    self.s.libraries[key] = bool(e.value)

                words = LIBRARY_KINDS.get(lib.kind, lib.kind)
                ui.checkbox(
                    f"{lib.name} ({words})", value=self.s.libraries.get(lib.id, lib.selected)
                ).on_value_change(pick).mark(f"library-{lib.id}")

    def users_view(self, preview: Preview) -> None:
        with ui.card().classes("w-full"):
            ui.label("Reading progress: match the source's users").classes("text-subtitle1")
            if not preview.users:
                ui.label(
                    "The source doesn't list its users to these credentials: the progress that "
                    "comes over is that of the account signed in, and it becomes yours."
                ).classes("text-caption").mark("no-users")
                return
            who = (
                "You can match anyone who can read the library."
                if self.ctx.me.is_admin
                else "You can match only yourself: an administrator can match other people."
            )
            ui.label(
                f"Each source user's progress goes to the EchoBook user you choose. {who}"
            ).classes("text-caption")
            options = {"": "Don't import their progress", **self.people}
            for person in preview.users:
                with ui.row().classes("w-full items-center gap-2"):
                    with ui.column().classes("gap-0 col-12 col-sm-5"):
                        ui.label(person.label).classes("text-body1")
                        notes = []
                        if person.suggested and person.mapped_to is None:
                            name = self.people.get(str(person.suggested))
                            if name:
                                notes.append(f"suggested: {name} (same name or email)")
                        if person.disabled:
                            notes.append("disabled on the source")
                        if notes:
                            ui.label("; ".join(notes)).classes("text-caption")

                    def pick(e: Any, key: str = person.id) -> None:
                        self.s.user_map[key] = str(e.value or "")

                    choice = ui.select(
                        options,
                        value=self.s.user_map.get(person.id, ""),
                        label=f"EchoBook user for {person.username}",
                    ).classes("col")
                    choice.on_value_change(pick).mark(f"map-{person.id}")

    def books_view(self, preview: Preview) -> None:
        with ui.card().classes("w-full").mark("preview-books"):
            shown = len(preview.books)
            ui.label("What would happen").classes("text-subtitle1")
            ui.label(
                f"The first {shown} books"
                + (" (there are more: the import looks at them all)" if preview.more else "")
                + "."
            ).classes("text-caption")
            with ui.row().classes("gap-1").props('aria-label="Counts"'):
                for status, count in preview.counts.items():
                    verdict_chip(status, count).mark(f"count-{status}")
            with ui.list().classes("w-full").props('aria-label="Books"'):
                for book in preview.books:
                    with ui.item().classes("w-full"), ui.item_section():
                        with ui.row().classes("w-full items-center gap-2"):
                            ui.label(book.title).classes("text-body1 col eb-ellipsis")
                            verdict_chip(book.status)
                        details = [
                            ", ".join(book.authors),
                            ", ".join(book.formats),
                            f"{book.files} file{'s' if book.files != 1 else ''}",
                            human_bytes(book.size) if book.size else "",
                        ]
                        ui.label(" · ".join(d for d in details if d)).classes("text-caption")
                        if book.book_id:
                            ui.link("Open the book here", f"/books/{book.book_id}")
            ui.button(
                "Apply the choices and refresh", icon="refresh", on_click=self.apply_choices
            ).props("outline no-caps").mark("refresh-preview")

    def chosen_libraries(self) -> list[str] | None:
        if not self.s.libraries or all(self.s.libraries.values()):
            return None  # every library, including ones added later
        return [key for key, on in self.s.libraries.items() if on]

    async def save_choices(self, extra: dict[str, Any] | None = None) -> bool:
        c = self.s.connection
        if c is None:
            return False
        libraries = self.chosen_libraries()
        if libraries == []:
            ui.notify("Tick at least one library", type="warning")
            return False
        mapping: dict[str, uuid.UUID | None] = {
            key: uuid.UUID(value) if value else None for key, value in self.s.user_map.items()
        }
        saved = await fetch(
            self.ctx.imports.update(
                c.id,
                config={"library_ids": libraries, **(extra or {})},
                user_map=mapping or None,
            )
        )
        if saved is None:
            return False
        self.s.connection = saved
        return True

    async def apply_choices(self) -> None:
        if await self.save_choices():
            await self.load_preview()

    # -- step 7: review mode and start ---------------------------------------------------------

    def start_step(self) -> None:
        self.start_view()

    @ui.refreshable_method
    def start_view(self) -> None:
        c = self.s.connection
        repo = self.chosen_repo() if hasattr(self, "repo") else None
        rule = (
            "approves new books automatically"
            if repo and repo.auto_approve
            else ("sends new books to Review")
        )
        options = {
            "follow": f"Follow the library's rule ({repo.name if repo else 'the library'} {rule})",
            "review": "Always review: every imported book waits in Review",
        }
        current = c.config.auto_approve if c else None
        if current is True:
            options["approve"] = "Approve automatically (set before)"
        value = {None: "follow", False: "review", True: "approve"}[current]
        ui.label("Review").classes("text-subtitle1")
        self.review = (
            ui.radio(options, value=value).props('aria-label="Review"').mark("review-mode")
        )
        ui.label(
            "Books approved automatically go straight into the library; the others wait on the "
            "Review page, where you can check them before they are added."
        ).classes("text-caption")
        self.progress = ui.checkbox(
            "Import reading and listening progress where the source has it",
            value=c.config.import_progress if c else True,
        ).mark("import-progress")
        ui.label(
            "Progress comes over for the source users matched on the preview step. The newest "
            "position wins: a place saved here more recently than on the source is kept."
        ).classes("text-caption")
        with ui.row().classes("gap-2"):
            ui.button("Start import", icon="play_arrow", on_click=self.start).props("no-caps").mark(
                "start-import"
            )
            ui.button("Save without starting", on_click=lambda: self.start(run=False)).props(
                "flat no-caps"
            ).mark("save-only")

    async def start(self, run: bool = True) -> None:
        c = self.s.connection
        if c is None:
            return
        auto = {"follow": None, "review": False, "approve": True}[str(self.review.value)]
        extra = {"auto_approve": auto, "import_progress": bool(self.progress.value)}
        if self.s.preview is not None:
            if not await self.save_choices(extra):
                return
        else:
            saved = await fetch(self.ctx.imports.update(c.id, config=extra))
            if saved is None:
                return
        if run:
            try:
                await self.ctx.imports.sync(c.id)
            except SignInRequired:
                to_sign_in()
                return
            except ApiError as exc:
                if exc.status != 409:
                    notify_error(exc)
                    return
                ui.notify("An import from this connection is already running.", type="warning")
            else:
                ui.notify("Import started", type="positive")
        else:
            ui.notify("Saved", type="positive")
        ui.navigate.to(f"/import/{c.id}")


async def people(ctx: Context) -> dict[str, str]:
    """Whom the source's users can be matched to: anyone (administrators), else yourself."""
    if not ctx.me.is_admin:
        return {str(ctx.me.id): f"{ctx.me.label} (you)"}
    users = await fetch(ctx.api.users()) or []
    return {
        str(u.id): (f"{u.label} (you)" if u.id == ctx.me.id else u.label)
        for u in users
        if u.is_active
    }


def intro() -> None:
    with ui.row().classes("w-full items-start no-wrap gap-2").mark("import-explainer"):
        ui.icon("info").props('aria-hidden="true"')
        with ui.column().classes("gap-1 col"):
            ui.label(EXPLAINER).classes("text-body2")
            help_link()


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


# -- pages -------------------------------------------------------------------------------------


def register(settings: Settings) -> None:
    @ui.page("/import")
    async def import_page() -> RedirectResponse | None:
        page = await shell(settings, "Import")
        if not isinstance(page, Page):
            return page
        client = ui.context.client
        with ui.column().classes("w-full q-pa-md gap-4") as area:
            with toolbar("Import"):
                ui.button(
                    "New import", icon="add", on_click=lambda: ui.navigate.to("/import/new")
                ).props("no-caps").mark("new-import")
            intro()
            ctx = await load_context(page)
            if ctx is None:
                return None
            connections = await fetch(ctx.imports.connections())
            if connections is None:
                return None
            jobs = await latest_jobs(ctx.api, connections)
            cards: dict[uuid.UUID, ConnectionCard] = {}
            empty = ui.label(
                "No connections yet. Choose New import to bring books in from another server."
            ).mark("no-connections")
            listing = ui.column().classes("w-full gap-2").props('aria-label="Connections"')

            def removed(key: uuid.UUID) -> None:
                card = cards.pop(key, None)
                if card is not None:
                    card.card.delete()
                empty.set_visibility(not cards)

            with listing:
                for connection in connections:
                    cards[connection.id] = ConnectionCard(
                        ctx, connection, jobs.get(connection.id), removed=removed, link=True
                    )
            empty.set_visibility(not cards)
        with area:
            follow_jobs(client, ctx, cards, area)
        return None

    @ui.page("/import/new")
    async def new_import() -> RedirectResponse | None:
        page = await shell(settings, "New import")
        if not isinstance(page, Page):
            return page
        with ui.column().classes("w-full q-pa-md gap-4"):
            with toolbar("New import"):
                ui.link("All imports", "/import")
            ctx = await load_context(page)
            if ctx is None:
                return None
            Wizard(ctx, None, await people(ctx))
        return None

    @ui.page("/import/{connection_id}/edit")
    async def edit_import(connection_id: str) -> RedirectResponse | None:
        page = await shell(settings, "Edit import")
        if not isinstance(page, Page):
            return page
        with ui.column().classes("w-full q-pa-md gap-4"):
            key = _uuid(connection_id)
            ctx = await load_context(page)
            connection = await fetch(ctx.imports.connection(key)) if ctx and key else None
            if ctx is None or connection is None:
                ui.label("There is no such connection, or it isn't yours.")
                ui.link("All imports", "/import")
                return None
            with toolbar(f"Edit {connection.name}"):
                ui.link("Back", f"/import/{connection.id}")
            Wizard(ctx, connection, await people(ctx))
        return None

    @ui.page("/import/{connection_id}")
    async def connection_page(connection_id: str, tab: str = "status") -> RedirectResponse | None:
        page = await shell(settings, "Import")
        if not isinstance(page, Page):
            return page
        client = ui.context.client
        with ui.column().classes("w-full q-pa-md gap-4") as area:
            key = _uuid(connection_id)
            ctx = await load_context(page)
            connection = await fetch(ctx.imports.connection(key)) if ctx and key else None
            if ctx is None or connection is None:
                ui.label("There is no such connection, or it isn't yours.")
                ui.link("All imports", "/import")
                return None
            with toolbar(connection.name):
                ui.link("All imports", "/import")
            jobs = await latest_jobs(ctx.api, [connection])
            with ui.tabs().props('aria-label="Connection"') as tabs:
                status_tab = ui.tab("status", "Status").mark("tab-status")
                records_tab = ui.tab("records", "Records").mark("tab-records")
            cards: dict[uuid.UUID, ConnectionCard] = {}
            with ui.tab_panels(tabs, value=records_tab if tab == "records" else status_tab).classes(
                "w-full"
            ):
                with ui.tab_panel(status_tab).classes("q-px-none gap-3"):
                    cards[connection.id] = ConnectionCard(
                        ctx,
                        connection,
                        jobs.get(connection.id),
                        removed=lambda _: ui.navigate.to("/import"),
                        link=False,
                    )
                    settings_card(ctx, connection)
                    intro()
                with ui.tab_panel(records_tab).classes("q-px-none"):
                    records = Records(ctx, connection)
                    await records.build()

            async def opened(e: Any) -> None:
                if e.value in ("records", records_tab):
                    await records.reload()

            tabs.on_value_change(opened)
        with area:
            follow_jobs(client, ctx, cards, area, records.reload)
        return None


def settings_card(ctx: Context, c: Connection) -> None:
    repo = ctx.repos.get(c.repo_id)
    rows = [
        ("Source", ctx.kind_label(c.kind)),
        ("Address" if c.config.url else "Folder", c.config.url or c.config.path or ""),
        ("Username", c.config.username or ""),
        (
            "Libraries",
            "every library" if c.config.library_ids is None else ", ".join(c.config.library_ids),
        ),
        ("Review", review_words(c.config.auto_approve, repo)),
        ("Reading progress", "imported" if c.config.import_progress else "not imported"),
        ("Users matched", str(len(c.user_map)) if c.user_map else "none"),
        ("Last checked", when(c.last_checked_at) or "never"),
    ]
    with ui.card().classes("w-full").mark("connection-settings"):
        ui.label("Settings").classes("text-subtitle1")
        for label, value in rows:
            if value:
                with ui.row().classes("w-full gap-2 no-wrap"):
                    ui.label(label).classes("text-caption").style("min-width: 8rem")
                    ui.label(value).classes("text-body2 col")


class Records:
    """What became of each of the source's books, with a status filter and paging."""

    PAGE = 50

    def __init__(self, ctx: Context, connection: Connection) -> None:
        self.ctx = ctx
        self.connection = connection
        self.status: RecordStatus | None = None
        self.loaded = 0
        self.total = 0

    async def build(self) -> None:
        with ui.row().classes("gap-1").props('role="group" aria-label="Show"'):
            self.filters: dict[str, ui.button] = {}
            for value, words in [("", "All"), *((s, RECORDS[s][0]) for s in RECORD_STATUSES)]:
                button = ui.button(words, on_click=lambda v=value: self.choose(v))
                button.props("dense no-caps outline").mark(f"filter-{value or 'all'}")
                self.filters[value] = button
        self.summary = ui.label().classes("text-caption").props('aria-live="polite"')
        self.listing = ui.list().classes("w-full").props('aria-label="Records"').mark("records")
        self.more = ui.button("Load more", on_click=self.load_more).props("flat no-caps")
        self.more.mark("records-more")
        await self.choose("")

    async def reload(self) -> None:
        """Read the records again (an import has finished, or the tab was opened)."""
        await self.choose("" if self.status is None else self.status)

    async def choose(self, value: str) -> None:
        self.status = value or None  # type: ignore[assignment]
        for key, button in self.filters.items():
            on = key == value
            button.props(f'aria-pressed="{str(on).lower()}"')
            button.props(remove="outline unelevated").props("unelevated" if on else "outline")
        self.listing.clear()
        self.loaded = 0
        await self.load_more()

    async def load_more(self) -> None:
        found = await fetch(
            self.ctx.imports.records(
                self.connection.id, self.status, limit=self.PAGE, offset=self.loaded
            )
        )
        if found is None:
            return
        self.total = found.total
        self.loaded += len(found.items)
        with self.listing:
            for record in found.items:
                with (
                    ui.item().classes("w-full").mark(f"record-{record.source_id}"),
                    ui.item_section(),
                ):
                    with ui.row().classes("w-full items-center gap-2"):
                        ui.label(record.title or record.source_id).classes("col eb-ellipsis")
                        record_chip(record.status)
                    if record.error:
                        ui.label(record.error).classes("text-caption")
                    with ui.row().classes("gap-3"):
                        if record.book_id:
                            ui.link("Open the book", f"/books/{record.book_id}").props(
                                f'aria-label="Open {record.title.replace(chr(34), "")}"'
                            )
                        if record.item_id:
                            ui.link("Review item", f"/review/{record.item_id}").props(
                                f'aria-label="Review item for {record.title.replace(chr(34), "")}"'
                            )
        if self.total == 0:
            self.summary.text = (
                "Nothing yet: records appear once an import has run."
                if self.status is None
                else "No books with this status."
            )
        else:
            self.summary.text = f"Showing {self.loaded} of {self.total}."
        self.more.set_visibility(self.loaded < self.total)
