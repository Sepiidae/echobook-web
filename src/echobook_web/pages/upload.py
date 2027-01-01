"""Upload: send ebooks and audiobooks to a repo.

The bytes go from the browser to this server's `/transfer` routes in chunks (see
`static/upload.js` and `media.py`), which stream them on to the API: no file is ever held
whole, in the browser or here. This page decides what becomes one book (each loose file, or
each folder, such as an audiobook's MP3s), starts each upload, shows every file's progress, and
when the bytes are in, finishes the upload and follows the identify job.

The browser reports to this page with events on the drop zone element:
- `eb-files {selection, files: [{path, size}]}` when files are picked or dropped;
- `eb-upload {item, state, ...}` as an upload goes: `progress` (position, received),
  `retrying`, `stalled` (gave up for now: offer Resume), `error` (the server refused: status,
  message) and `sent` (every byte has arrived).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi.responses import RedirectResponse
from nicegui import app, ui
from nicegui.events import GenericEventArguments

from ..api import ApiError, EchoBookApi, IngestItemDetail, JobDetail, Repo, SignInRequired
from ..config import Settings
from ..shell import Page, attempt, confirm, fetch, human_bytes, no_access, shell, to_sign_in
from .widgets import JobWatch, guarded, writable

STATIC = Path(__file__).resolve().parent.parent / "static"
AUDIO = (".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".opus", ".flac", ".wav")


@dataclass
class Picked:
    """Files the browser offered: `files[i]` is (path, size) of its i-th file."""

    selection: str
    files: list[tuple[str, int]]


@dataclass
class Group:
    """What becomes one book: a name and the indexes of its files in the selection."""

    name: str
    indexes: list[int]


def group(picked: Picked, together: bool) -> list[Group]:
    """Each top-level folder is one book; loose files are one book each, or all one book when
    `together`."""
    folders: dict[str, list[int]] = {}
    loose: list[int] = []
    for i, (path, _) in enumerate(picked.files):
        top, slash, _ = path.partition("/")
        if slash:
            folders.setdefault(top, []).append(i)
        else:
            loose.append(i)
    groups = [Group(name, indexes) for name, indexes in folders.items()]
    if together and loose:
        first = Path(picked.files[loose[0]][0]).stem
        groups.append(Group(first, loose))
    else:
        groups.extend(Group(picked.files[i][0], [i]) for i in loose)
    return groups


def all_audio(picked: Picked) -> bool:
    return bool(picked.files) and all(p.lower().endswith(AUDIO) for p, _ in picked.files)


def payload(event: GenericEventArguments) -> dict[str, Any]:
    """The first argument of a browser event (the simulated browser in tests passes it bare)."""
    args = event.args
    if isinstance(args, list):
        args = args[0] if args else {}
    return args if isinstance(args, dict) else {}


class UploadCard:
    """One upload: every file's progress, and what to do next."""

    def __init__(
        self,
        page: UploadPage,
        item: IngestItemDetail,
        selection: str | None,
        indexes: list[int],
    ) -> None:
        self.page = page
        self.item = item
        self.selection = selection
        self.indexes = indexes
        self.received = {f.position: f.received for f in item.files}
        self.sizes = {f.position: f.size for f in item.files}
        self.card = ui.card().classes("w-full").mark(f"upload-{item.id}")
        self.card.props(f'role="group" aria-label="Upload of {item.name}"')
        with self.card:
            with ui.row().classes("w-full items-center gap-2"):
                ui.icon("upload_file").props('aria-hidden="true"')
                ui.label(item.name).classes("text-subtitle1")
                ui.space()
                self.buttons = ui.row().classes("gap-1")
            self.status = ui.label("Waiting to start…").classes("text-body2")
            self.status.props('aria-live="polite"')
            self.bars: dict[int, tuple[ui.linear_progress, ui.label]] = {}
            with ui.column().classes("w-full gap-1"):
                for f in item.files:
                    with ui.row().classes("w-full items-center no-wrap gap-2"):
                        ui.label(f.path).classes("col-5 ellipsis")
                        bar = ui.linear_progress(0, show_value=False).classes("col")
                        bar.props(f'aria-label="{f.path} upload progress" role="progressbar"')
                        text = ui.label("").classes("text-caption col-3 text-right")
                    self.bars[f.position] = (bar, text)
                    self.show(f.position)
            self.after = ui.column().classes("w-full")
        self.set_buttons(cancel=True)

    # drawing --------------------------------------------------------------------------------

    def show(self, position: int) -> None:
        bar, text = self.bars[position]
        got, size = self.received.get(position, 0), self.sizes[position]
        bar.value = got / size if size else 1
        bar.props(f'aria-valuenow="{round(100 * got / size) if size else 100}"')
        text.text = f"{human_bytes(got)} of {human_bytes(size)}"

    def set_buttons(self, *, cancel: bool = False, resume: bool = False) -> None:
        self.buttons.clear()
        with self.buttons:
            if resume:
                ui.button("Resume", icon="play_arrow", on_click=self.resume).props(
                    "flat dense"
                ).mark(f"resume-{self.item.id}")
            if cancel:
                ui.button("Cancel", icon="close", on_click=self.cancel).props(
                    "flat dense color=negative"
                ).mark(f"cancel-{self.item.id}")

    # events from the browser ----------------------------------------------------------------

    async def handle(self, data: dict[str, Any]) -> None:
        state = data.get("state")
        if state == "progress":
            position = int(data.get("position", 0))
            if position in self.sizes:
                self.received[position] = int(data.get("received", 0))
                self.show(position)
                self.status.text = "Uploading…"
        elif state == "retrying":
            self.status.text = (
                f"The connection dropped ({data.get('message', '')}): trying again "
                f"(attempt {data.get('attempt', 1)})…"
            )
        elif state == "stalled":
            self.status.text = (
                f"The upload stopped: {data.get('message', 'the connection was lost')}. "
                "Resume carries on from what the server has."
            )
            self.set_buttons(cancel=True, resume=True)
        elif state == "error":
            message = str(data.get("message") or "the server refused the upload")
            self.fail(message[:1].upper() + message[1:], status=int(data.get("status") or 0))
        elif state == "sent":
            await self.complete()

    def fail(self, message: str, *, status: int = 0) -> None:
        if status == 413:
            message = f"Too large: {message}"
        self.status.text = message
        self.status.classes("text-negative")
        ui.notify(message, type="negative", multi_line=True, close_button="Dismiss")
        self.set_buttons(cancel=True, resume=status not in (403, 404, 413, 422))

    # actions --------------------------------------------------------------------------------

    def start(self) -> None:
        if self.selection is None:
            return
        self.status.text = "Uploading…"
        self.status.classes(remove="text-negative")
        self.set_buttons(cancel=True)
        ui.run_javascript(
            f"EchoBookUpload.start({self.page.zone.id}, {json.dumps(self.selection)}, "
            f"{json.dumps(str(self.item.id))}, {json.dumps(self.indexes)})"
        )

    def resume(self) -> None:
        self.start()

    async def cancel(self) -> None:
        with self.card:
            sure = await confirm(f"Cancel the upload of {self.item.name}?", "Cancel upload")
        if not sure:
            return
        ui.run_javascript(f"EchoBookUpload.cancel({json.dumps(str(self.item.id))})")
        with self.card:
            done = await attempt(self.page.api.reject(self.item.id), "Upload cancelled")
        if done:
            self.page.forget(self.item.id)
            self.card.delete()

    async def complete(self) -> None:
        self.status.text = "Finishing…"
        self.set_buttons()
        with self.card:
            result = await guarded(self.page.api.complete_upload(self.item.id))
        if isinstance(result, ApiError):
            if not isinstance(result, SignInRequired):
                with self.card:
                    self.fail(result.message, status=result.status)
                if result.status == 413:  # over quota now: space may be freed, then finish
                    with self.buttons:
                        ui.button("Try again", icon="replay", on_click=self.complete).props(
                            "flat dense"
                        ).mark(f"complete-{self.item.id}")
            return
        self.item = result
        for position, size in self.sizes.items():
            self.received[position] = size
            self.show(position)
        self.status.text = "Uploaded. Reading the book…"
        if result.job_id is None:
            await self.identified(None)
            return
        with self.after:
            JobWatch(self.page.api, result.job_id, "Identifying", self.identified)

    async def identified(self, _: JobDetail | None) -> None:
        with self.card:
            item = await fetch(self.page.api.ingest_item(self.item.id))
        if item is None:
            return
        self.item = item
        with self.after:
            if item.status == "needs_review":
                self.status.text = "Ready for review."
                ui.link("Review it", f"/review/{item.id}").mark(f"review-link-{item.id}")
            elif item.status == "failed":
                self.status.text = f"The server couldn't use this upload: {item.error}"
                self.status.classes("text-negative")
                ui.button("Discard", icon="delete", on_click=self.discard).props(
                    "flat dense color=negative"
                ).mark(f"discard-{item.id}")
            elif item.book_id is not None:
                self.status.text = "Added to the library."
                ui.link("Open the book", f"/books/{item.book_id}")
            else:
                self.status.text = f"Status: {item.status.replace('_', ' ')}."

    async def discard(self) -> None:
        with self.card:
            if await attempt(self.page.api.reject(self.item.id), "Discarded"):
                self.card.delete()


class UploadPage:
    def __init__(self, api: EchoBookApi, repos: list[Repo]) -> None:
        self.api = api
        self.repos = repos
        self.cards: dict[uuid.UUID, UploadCard] = {}
        self.picked: Picked | None = None
        self.resuming: IngestItemDetail | None = None

    def forget(self, item_id: uuid.UUID) -> None:
        self.cards.pop(item_id, None)

    def build(self) -> None:
        options = {str(repo.id): repo.name for repo in self.repos}
        with ui.column().classes("w-full q-pa-md gap-4"):
            ui.label("Upload").classes("text-h5")
            self.repo = (
                ui.select(options, value=next(iter(options)), label="Repository")
                .classes("w-full")
                .style("max-width: 480px")
                .mark("repo")
            )
            self.zone = (
                ui.card()
                .classes("w-full items-center q-pa-lg")
                .style("border: 2px dashed currentColor")
                .props('role="region" aria-label="Drop files or folders here"')
                .mark("upload-zone")
            )
            with self.zone:
                ui.icon("cloud_upload", size="48px").props('aria-hidden="true"')
                ui.label("Drop ebooks, audiobooks or folders here").classes("text-subtitle1")
                ui.label(
                    "EPUB, PDF, MOBI, AZW3, CBZ, M4B, MP3 and more. A folder (such as an "
                    "audiobook's MP3s) becomes one book."
                ).classes("text-caption text-center")
                self.file_input = ui.element("input").props("type=file multiple hidden")
                self.folder_input = ui.element("input").props(
                    "type=file multiple webkitdirectory hidden"
                )
                with ui.row().classes("gap-2"):
                    ui.button(
                        "Choose files",
                        icon="attach_file",
                        on_click=lambda: ui.run_javascript(
                            f"getHtmlElement({self.file_input.id}).click()"
                        ),
                    )
                    ui.button(
                        "Choose a folder",
                        icon="folder_open",
                        on_click=lambda: ui.run_javascript(
                            f"getHtmlElement({self.folder_input.id}).click()"
                        ),
                    ).props("outline")
            self.zone.on("eb-files", self.on_files)
            self.zone.on("eb-upload", self.on_upload)
            self.chosen = ui.column().classes("w-full gap-2").mark("chosen")
            ui.label("Uploads").classes("text-h6")
            self.uploads = ui.column().classes("w-full gap-2")
            self.unfinished = ui.column().classes("w-full gap-2")
        ui.run_javascript(
            f"EchoBookUpload.bind({self.zone.id}, {self.file_input.id}, {self.folder_input.id})"
        )

    # choosing -------------------------------------------------------------------------------

    def on_files(self, event: GenericEventArguments) -> None:
        data = payload(event)
        files = [
            (str(f.get("path", "")), int(f.get("size", 0)))
            for f in data.get("files", [])
            if isinstance(f, dict)
        ]
        picked = Picked(str(data.get("selection", "")), files)
        if self.resuming is not None:
            self.resume_with(self.resuming, picked)
            return
        empty = [p for p, size in files if size <= 0]
        if empty:
            ui.notify(f"Empty files can't be uploaded: {', '.join(empty[:3])}", type="warning")
        picked.files = [(p, s) for p, s in files if s > 0]
        self.picked = picked
        self.draw_chosen(together=all_audio(picked) and len(picked.files) > 1)

    def draw_chosen(self, together: bool) -> None:
        picked = self.picked
        self.chosen.clear()
        if picked is None or not picked.files:
            return
        with self.chosen, ui.card().classes("w-full"):
            groups = group(picked, together)
            total = sum(size for _, size in picked.files)
            ui.label(
                f"{len(picked.files)} file{'s' if len(picked.files) != 1 else ''}, "
                f"{human_bytes(total)}: {len(groups)} book{'s' if len(groups) != 1 else ''}"
            ).classes("text-subtitle1")
            if any("/" not in path for path, _ in picked.files) and len(picked.files) > 1:
                ui.switch(
                    "These files are one book",
                    value=together,
                    on_change=lambda e: self.draw_chosen(bool(e.value)),
                ).mark("together")
            with ui.list().props("dense bordered separator").classes("w-full"):
                for g in groups:
                    with ui.item(), ui.item_section():
                        ui.item_label(g.name)
                        ui.item_label(
                            ", ".join(picked.files[i][0] for i in g.indexes[:5])
                            + (" …" if len(g.indexes) > 5 else "")
                        ).props("caption")
            with ui.row().classes("w-full justify-end"):
                ui.button("Clear", on_click=self.clear).props("flat")
                ui.button("Upload", icon="upload", on_click=lambda: self.upload(groups)).mark(
                    "start-upload"
                )

    def clear(self) -> None:
        if self.picked is not None:
            ui.run_javascript(f"EchoBookUpload.forget({json.dumps(self.picked.selection)})")
        self.picked = None
        self.chosen.clear()

    async def upload(self, groups: list[Group]) -> None:
        picked = self.picked
        if picked is None:
            return
        repo_id = uuid.UUID(str(self.repo.value))
        self.chosen.clear()
        self.picked = None
        for g in groups:
            files = [picked.files[i] for i in g.indexes]
            with self.uploads:
                item = await guarded(self.api.create_upload(repo_id, g.name, files))
                if isinstance(item, ApiError):
                    if not isinstance(item, SignInRequired):
                        prefix = "Too large" if item.status == 413 else "Refused"
                        ui.notify(
                            f"{g.name}: {prefix}: {item.message}",
                            type="negative",
                            multi_line=True,
                            close_button="Dismiss",
                        )
                        with ui.card().classes("w-full").mark("upload-refused"):
                            ui.label(g.name).classes("text-subtitle1")
                            ui.label(f"{prefix}: {item.message}").classes("text-negative")
                    continue
                card = UploadCard(self, item, picked.selection, g.indexes)
                self.cards[item.id] = card
                card.start()

    async def on_upload(self, event: GenericEventArguments) -> None:
        data = payload(event)
        try:
            item_id = uuid.UUID(str(data.get("item")))
        except ValueError:
            return
        card = self.cards.get(item_id)
        if card is not None:
            with card.card:
                await card.handle(data)

    # unfinished uploads ---------------------------------------------------------------------

    async def load_unfinished(self, me_id: uuid.UUID) -> None:
        page = await fetch(self.api.ingest_items(status="uploading", limit=50))
        if page is None:
            return
        mine = [item for item in page.items if item.uploader_id == me_id]
        self.unfinished.clear()
        if not mine:
            return
        with self.unfinished:
            ui.label("Unfinished uploads").classes("text-subtitle1")
            for item in mine:
                card = ui.card().classes("w-full").mark(f"unfinished-{item.id}")
                with card, ui.row().classes("w-full items-center gap-2"):
                    ui.label(item.name).classes("text-subtitle2")
                    ui.label(
                        f"{human_bytes(item.received)} of {human_bytes(item.total_size)}"
                    ).classes("text-caption")
                    ui.space()
                    ui.button(
                        "Resume",
                        icon="play_arrow",
                        on_click=lambda i=item.id: self.ask_files(i),
                    ).props("flat dense").mark(f"resume-unfinished-{item.id}")
                    ui.button(
                        "Discard",
                        icon="delete",
                        on_click=lambda i=item.id, c=card: self.discard(i, c),
                    ).props("flat dense color=negative").mark(f"discard-{item.id}")

    async def ask_files(self, item_id: uuid.UUID) -> None:
        item = await fetch(self.api.ingest_item(item_id))
        if item is None:
            return
        self.resuming = item
        ui.notify(
            f"Choose or drop the same files again to carry on uploading {item.name}.",
            multi_line=True,
        )

    def resume_with(self, item: IngestItemDetail, picked: Picked) -> None:
        """Match the files picked again to the upload's files, by path (or name) and size."""
        self.resuming = None
        by_path = {(path, size): i for i, (path, size) in enumerate(picked.files)}
        by_name = {(Path(path).name, size): i for i, (path, size) in enumerate(picked.files)}
        indexes: list[int] = []
        for f in sorted(item.files, key=lambda f: f.position):
            index = by_path.get((f.path, f.size), by_name.get((Path(f.path).name, f.size)))
            if index is None:
                ui.notify(
                    f"These aren't the files of {item.name}: {f.path} is missing.",
                    type="warning",
                    multi_line=True,
                )
                return
            indexes.append(index)
        with self.uploads:
            card = UploadCard(self, item, picked.selection, indexes)
        self.cards[item.id] = card
        self.unfinished.clear()
        card.start()

    async def discard(self, item_id: uuid.UUID, card: ui.card) -> None:
        with card:
            sure = await confirm("Discard this unfinished upload?", "Discard")
            if sure and await attempt(self.api.reject(item_id), "Discarded"):
                card.delete()


def register(settings: Settings) -> None:
    app.add_static_files("/static/echobook", STATIC)

    @ui.page("/upload")
    async def upload_page() -> RedirectResponse | None:
        page = await shell(settings, "Upload")
        if not isinstance(page, Page):
            return page
        ui.add_head_html('<script src="/static/echobook/upload.js"></script>')
        repos = await fetch(page.api.repos())
        if repos is None:
            return None
        targets = writable(repos)
        if not targets:
            with ui.column().classes("w-full q-pa-md"):
                no_access(
                    "You can't add books to any repository yet. Create one under Repositories, "
                    "or ask its owner for write access."
                )
            return None
        view = UploadPage(page.api, targets)
        view.build()
        try:
            await view.load_unfinished(page.me.id)
        except SignInRequired:
            to_sign_in()
        return None
