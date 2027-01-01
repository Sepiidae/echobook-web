"""Upload: send ebooks and audiobooks to a repo.

The bytes go from the browser to this server's `/transfer` routes in chunks (see
`static/upload.js` and `media.py`), which stream them on to the API: no file is ever held
whole, in the browser or here. This page proposes what becomes one book (`group`), lets the
user combine, split and trim those books, starts each upload and shows every file's progress.
When the bytes are in, the browser finishes the upload itself (through `/transfer`, so it
works even if this page's connection has dropped), and the page follows the identify job.

The browser reports to this page with events on the drop zone element:
- `eb-files {selection, files: [{path, size}]}` when files are picked or dropped;
- `eb-upload {item, state, ...}` as an upload goes: `progress` (position, received),
  `retrying`, `stalled` (gave up for now: offer Resume), `file-error` (position, message,
  status: that file wasn't sent), `incomplete` (some files weren't sent), `error` (message,
  status, and `stage: complete` if finishing failed) and `completed` (finished: follow the job).
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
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
# A zip of audio tracks is one audiobook file to the server (the identify job unpacks it).
AUDIO_LIKE = (*AUDIO, ".zip")
EBOOK = (
    ".epub",
    ".kepub",
    ".pdf",
    ".mobi",
    ".azw",
    ".azw3",
    ".kfx",
    ".prc",
    ".fb2",
    ".djvu",
    ".cbz",
    ".cbr",
    ".cb7",
    ".lit",
)
SYSTEM_FILES = frozenset({"thumbs.db", "desktop.ini", "__macosx"})
# "CD 1", "Disc 02", "Disk1", "Part 3", "pt.4", "CD 1 of 9": a slice of one book's audio. A
# whole-name match, so a book folder such as "Part 1 - The Fellowship" is not one.
DISC = re.compile(r"(?:cd|disc|disk|part|pt)[\s._-]*\d{1,3}(?:\s*(?:of|/)\s*\d{1,3})?", re.I)
# Words too common to say which ebook a folder's extras describe.
COMMON_WORDS = frozenset({"the", "and", "for", "with", "book", "books", "series", "edition"})


@dataclass
class Picked:
    """Files the browser offered: `files[i]` is (path, size) of its i-th file. Indexes are the
    browser's own, so they stay valid for `EchoBookUpload.start` whatever is left out."""

    selection: str
    files: list[tuple[str, int]]


@dataclass
class Group:
    """What becomes one book: a name and the indexes of its files in the selection."""

    name: str
    indexes: list[int]


def hidden(path: str) -> bool:
    """A hidden or system file, or one inside a hidden folder: `.DS_Store`, AppleDouble `._x`
    files, `Thumbs.db`, `desktop.ini`, `__MACOSX/...`. These are never part of a book (and
    macOS resource forks often can't be read by the browser at all)."""
    return any(
        part.startswith(".") or part.casefold() in SYSTEM_FILES for part in path.split("/") if part
    )


def left_out(picked: Picked) -> list[tuple[int, str]]:
    """Files that won't be uploaded, with the reason: hidden or system files, and empty ones
    (the server refuses those)."""
    out: list[tuple[int, str]] = []
    for i, (path, size) in enumerate(picked.files):
        if hidden(path):
            out.append((i, "hidden or system file"))
        elif size <= 0:
            out.append((i, "empty"))
    return out


def _unit(path: str) -> str:
    """The folder that holds a file's book: its own folder, with disc or part folders merged
    into their parent. "" for files chosen directly."""
    parts = [p for p in path.split("/") if p][:-1]
    while parts and DISC.fullmatch(parts[-1].strip()):
        parts.pop()
    return "/".join(parts)


def _words(text: str) -> set[str]:
    return {w for w in re.split(r"[^0-9a-z]+", text.casefold()) if len(w) > 2} - COMMON_WORDS


def _stem(path: str) -> str:
    return PurePosixPath(path).stem.casefold()


def group(picked: Picked) -> list[Group]:
    """Propose what becomes one book.

    - The folder a book's files sit in is the unit (not the top-level folder chosen), with disc
      or part folders ("CD 1", "Disc 2", "Part 3") merged into their parent.
    - A folder with at most one ebook is one book: the ebook, the audio and the extras (cover,
      desc.txt, book.opf, metadata.json, .cue, ...).
    - A folder with several ebooks: each ebook is a book, and any audio is one audiobook. An
      extra goes with the ebook of the same name; the rest go with the audiobook, or else with
      the ebook whose name shares the most words with the folder's (else they're left out).
    - A folder with only extras (a stray cover or desc.txt) is no book: they're left out.
    - Files chosen directly are a book each, except audio tracks, which are one audiobook.
    - Hidden, system and empty files are left out (`left_out`).
    """
    skip = {i for i, _ in left_out(picked)}
    units: dict[str, list[int]] = {}
    for i, (path, _) in enumerate(picked.files):
        if i not in skip:
            units.setdefault(_unit(path), []).append(i)
    groups: list[Group] = []
    for unit, indexes in units.items():
        paths = {i: picked.files[i][0] for i in indexes}
        audio = [i for i in indexes if paths[i].lower().endswith(AUDIO_LIKE)]
        ebooks = [i for i in indexes if paths[i].lower().endswith(EBOOK)]
        extras = [i for i in indexes if i not in audio and i not in ebooks]
        if not unit:  # chosen directly
            if audio:
                groups.append(Group(PurePosixPath(paths[audio[0]]).stem, audio))
            groups.extend(Group(paths[i], [i]) for i in [*ebooks, *extras] if i not in audio)
            groups.sort(key=lambda g: g.indexes[0])
            continue
        name = PurePosixPath(unit).name
        if not audio and not ebooks:
            continue  # only extras (a stray cover or desc.txt): nothing to be a book
        if len(ebooks) <= 1:
            groups.append(Group(name, indexes))
            continue
        books = {i: [i] for i in ebooks}
        spare: list[int] = []
        by_stem = {_stem(paths[i]): i for i in ebooks}
        for i in extras:
            match = by_stem.get(_stem(paths[i]))
            (books[match] if match is not None else spare).append(i)
        if audio:
            groups.append(Group(name, sorted(audio + spare)))
        elif spare:
            folder = _words(name)
            score = {i: len(folder & _words(PurePosixPath(paths[i]).stem)) for i in ebooks}
            best = max(ebooks, key=lambda i: score[i])
            if score[best] > 0:
                books[best].extend(spare)
        groups.extend(Group(PurePosixPath(paths[i]).stem, sorted(books[i])) for i in ebooks)
    return groups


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
            self.problems: dict[int, ui.row] = {}
            with ui.column().classes("w-full gap-1"):
                for f in item.files:
                    with ui.row().classes("w-full items-center no-wrap gap-2"):
                        ui.label(f.path).classes("col-5 ellipsis")
                        bar = ui.linear_progress(0, show_value=False).classes("col")
                        bar.props(f'aria-label="{f.path} upload progress" role="progressbar"')
                        text = ui.label("").classes("text-caption col-3 text-right")
                    self.problems[f.position] = ui.row().classes("w-full items-center gap-1")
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

    def file_failed(self, position: int, message: str, status: int) -> None:
        """One file couldn't be sent: say why beside it, and offer Retry and Remove."""
        row = self.problems.get(position)
        if row is None:
            return
        row.clear()
        with row:
            ui.icon("error", color="negative").props('aria-hidden="true"')
            text = message[:1].upper() + message[1:]
            if status == 413:
                text = f"Too large: {text}"
            ui.label(f"Not sent: {text}").classes("text-negative text-body2").props(
                'role="alert"'
            ).mark(f"file-error-{self.item.id}-{position}")
            ui.space()
            if self.selection is not None:
                ui.button("Retry", icon="replay", on_click=self.start).props("flat dense").mark(
                    f"retry-{self.item.id}-{position}"
                )
                ui.button(
                    "Remove", icon="remove_circle_outline", on_click=lambda: self.remove(position)
                ).props("flat dense color=negative").mark(f"remove-{self.item.id}-{position}")

    # events from the browser ----------------------------------------------------------------

    async def handle(self, data: dict[str, Any]) -> None:
        state = data.get("state")
        position = int(data.get("position") or 0)
        if state == "progress":
            if position in self.sizes:
                self.received[position] = int(data.get("received", 0))
                self.show(position)
                self.status.text = "Uploading…"
        elif state == "retrying":
            where = f" on file {position + 1}" if "position" in data else ""
            self.status.text = (
                f"No progress{where} ({data.get('message', '')}): trying again "
                f"(attempt {data.get('attempt', 1)})…"
            )
        elif state == "stalled":
            self.status.text = (
                f"The upload stopped: {data.get('message', 'the connection was lost')}. "
                "Resume carries on from what the server has."
            )
            self.set_buttons(cancel=True, resume=True)
        elif state == "file-error":
            self.file_failed(position, str(data.get("message") or "failed"), _status(data))
        elif state == "incomplete":
            failed = int(data.get("failed") or 1)
            self.fail(
                f"{failed} file{'s' if failed != 1 else ''} couldn't be sent: retry, or remove "
                f"{'them' if failed != 1 else 'it'}.",
                status=0,
                notify=False,
            )
        elif state == "error":
            message = str(data.get("message") or "the server refused the upload")
            self.fail(message[:1].upper() + message[1:], status=_status(data))
            if data.get("stage") == "complete":
                self.offer_complete()
        elif state == "completed":
            await self.completed()
        elif state == "sent":  # every byte is in, but the browser couldn't say so itself
            await self.complete()

    def fail(self, message: str, *, status: int = 0, notify: bool = True) -> None:
        if status == 413:
            message = f"Too large: {message}"
        self.status.text = message
        self.status.classes("text-negative")
        if notify:
            ui.notify(message, type="negative", multi_line=True, close_button="Dismiss")
        self.set_buttons(cancel=True, resume=status not in (403, 404, 413, 422))

    def offer_complete(self) -> None:
        with self.buttons:
            ui.button("Try again", icon="replay", on_click=self.complete).props("flat dense").mark(
                f"complete-{self.item.id}"
            )

    # actions --------------------------------------------------------------------------------

    def start(self) -> None:
        if self.selection is None:
            return
        self.status.text = "Uploading…"
        self.status.classes(remove="text-negative")
        for row in self.problems.values():
            row.clear()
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

    async def remove(self, position: int) -> None:
        """Leave one file out. The server fixes an upload's files when it starts, so this
        starts the book again without it (the other files are sent again)."""
        keep = [
            f for f in sorted(self.item.files, key=lambda f: f.position) if f.position != position
        ]
        gone = next((f.path for f in self.item.files if f.position == position), "the file")
        if not keep:
            await self.cancel()
            return
        again = sum(f.size for f in keep)
        with self.card:
            sure = await confirm(
                f"Leave {gone} out of {self.item.name}? The upload starts again without it, "
                f"and {human_bytes(again)} is sent again.",
                "Remove file",
            )
        if not sure:
            return
        ui.run_javascript(f"EchoBookUpload.cancel({json.dumps(str(self.item.id))})")
        with self.card:
            if not await attempt(self.page.api.reject(self.item.id)):
                return
            item = await guarded(
                self.page.api.create_upload(
                    self.item.repo_id, self.item.name, [(f.path, f.size) for f in keep]
                )
            )
        if isinstance(item, ApiError):
            if not isinstance(item, SignInRequired):
                with self.card:
                    self.fail(item.message, status=item.status)
                self.set_buttons()
            return
        self.page.forget(self.item.id)
        indexes = [self.indexes[f.position] for f in keep]
        with self.page.uploads:
            card = UploadCard(self.page, item, self.selection, indexes)
        self.card.delete()
        self.page.cards[item.id] = card
        card.start()

    async def complete(self) -> None:
        """Finish the upload from here (the browser normally does it itself)."""
        self.status.text = "Finishing…"
        self.set_buttons()
        with self.card:
            result = await guarded(self.page.api.complete_upload(self.item.id))
        if isinstance(result, ApiError):
            if not isinstance(result, SignInRequired):
                with self.card:
                    self.fail(result.message, status=result.status)
                if result.status not in (403, 404):  # e.g. over quota now: space may be freed
                    self.offer_complete()
            return
        await self.finished(result)

    async def completed(self) -> None:
        """The browser finished the upload: follow what happens next."""
        with self.card:
            item = await fetch(self.page.api.ingest_item(self.item.id))
        if item is not None:
            await self.finished(item)

    async def finished(self, item: IngestItemDetail) -> None:
        self.item = item
        self.set_buttons()
        self.status.classes(remove="text-negative")
        for position, size in self.sizes.items():
            self.received[position] = size
            self.show(position)
        self.status.text = "Uploaded. Reading the book…"
        if item.job_id is None or item.status != "identifying":
            await self.identified(None)
            return
        with self.after:
            JobWatch(self.page.api, item.job_id, "Identifying", self.identified)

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
            elif item.status == "identifying" and item.job_id is not None:
                JobWatch(self.page.api, item.job_id, "Identifying", self.identified)
            else:
                self.status.text = f"Status: {item.status.replace('_', ' ')}."

    async def discard(self) -> None:
        with self.card:
            if await attempt(self.page.api.reject(self.item.id), "Discarded"):
                self.card.delete()


def _status(data: dict[str, Any]) -> int:
    try:
        return int(data.get("status") or 0)
    except (TypeError, ValueError):
        return 0


class UploadPage:
    def __init__(self, api: EchoBookApi, repos: list[Repo]) -> None:
        self.api = api
        self.repos = repos
        self.cards: dict[uuid.UUID, UploadCard] = {}
        self.picked: Picked | None = None
        self.groups: list[Group] = []
        self.selected: set[int] = set()  # ids of groups ticked for "Combine"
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
                    "EPUB, PDF, MOBI, AZW3, CBZ, M4B, MP3 and more. Each folder of a book's files "
                    "(such as an audiobook's MP3s, with its cover) becomes one book; you can "
                    "check and change the grouping before uploading."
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
        empty = [files[i][0] for i, why in left_out(picked) if why == "empty"]
        if empty:
            ui.notify(f"Empty files can't be uploaded: {', '.join(empty[:3])}", type="warning")
        self.picked = picked
        self.groups = group(picked)
        self.selected = set()
        self.draw_chosen()

    def draw_chosen(self) -> None:
        """The proposed books, which the user can combine, split and trim before uploading."""
        picked = self.picked
        self.chosen.clear()
        self.groups = [g for g in self.groups if g.indexes]
        if picked is None:
            return
        with self.chosen, ui.card().classes("w-full"):
            count = sum(len(g.indexes) for g in self.groups)
            total = sum(picked.files[i][1] for g in self.groups for i in g.indexes)
            n = len(self.groups)
            ui.label(
                f"{count} file{'s' if count != 1 else ''}, {human_bytes(total)}: "
                f"{n} book{'s' if n != 1 else ''}"
            ).classes("text-subtitle1").mark("chosen-summary")
            if n > 1:
                ui.label(
                    "Tick books that belong together and combine them, or split a book into "
                    "one per file."
                ).classes("text-caption")
            for gi, g in enumerate(self.groups):
                self.draw_group(picked, gi, g)
            used = {i for g in self.groups for i in g.indexes}
            reasons = dict(left_out(picked))
            out = [
                (path, reasons.get(i, "not part of any book"))
                for i, (path, _) in enumerate(picked.files)
                if i not in used
            ]
            if out:
                with (
                    ui.expansion(f"Left out ({len(out)})", icon="block")
                    .classes("w-full")
                    .mark("left-out")
                ):
                    for path, why in out:
                        ui.label(f"{path}: {why}").classes("text-caption")
            with ui.row().classes("w-full justify-end gap-2"):
                if n > 1:
                    ui.button("Combine selected", icon="merge", on_click=self.combine).props(
                        "flat"
                    ).mark("combine").set_enabled(len(self.selected) > 1)
                ui.button("Clear", on_click=self.clear).props("flat")
                ui.button("Upload", icon="upload", on_click=self.upload).mark(
                    "start-upload"
                ).set_enabled(bool(self.groups))

    def draw_group(self, picked: Picked, gi: int, g: Group) -> None:
        key = id(g)
        with ui.card().classes("w-full q-pa-sm").props("flat bordered").mark(f"group-{gi}"):
            with ui.row().classes("w-full items-center no-wrap gap-2"):
                if len(self.groups) > 1:
                    ui.checkbox(
                        value=key in self.selected,
                        on_change=lambda e, k=key: self.tick(k, bool(e.value)),
                    ).props(f'aria-label="Select {g.name}"').mark(f"select-{gi}")
                ui.input("Book", value=g.name).props("dense").classes("col").on_value_change(
                    lambda e, grp=g: setattr(grp, "name", str(e.value or "").strip() or grp.name)
                ).mark(f"name-{gi}")
                size = sum(picked.files[i][1] for i in g.indexes)
                ui.label(
                    f"{len(g.indexes)} file{'s' if len(g.indexes) != 1 else ''}, "
                    f"{human_bytes(size)}"
                ).classes("text-caption")
                if len(g.indexes) > 1:
                    ui.button(icon="call_split", on_click=lambda grp=g: self.split(grp)).props(
                        'flat dense round aria-label="Split into one book per file"'
                    ).tooltip("Split into one book per file").mark(f"split-{gi}")
            with (
                ui.expansion(
                    ", ".join(PurePosixPath(picked.files[i][0]).name for i in g.indexes[:4])
                    + (f" and {len(g.indexes) - 4} more" if len(g.indexes) > 4 else "")
                )
                .classes("w-full text-caption")
                .mark(f"files-{gi}")
            ):
                for i in g.indexes:
                    path, size = picked.files[i]
                    with ui.row().classes("w-full items-center no-wrap gap-2"):
                        ui.label(path).classes("col ellipsis text-caption")
                        ui.label(human_bytes(size)).classes("text-caption")
                        ui.button(
                            icon="close", on_click=lambda grp=g, i=i: self.drop_file(grp, i)
                        ).props(f'flat dense round size=sm aria-label="Remove {path}"').tooltip(
                            "Remove this file"
                        ).mark(f"remove-file-{i}")

    def tick(self, key: int, on: bool) -> None:
        if on:
            self.selected.add(key)
        else:
            self.selected.discard(key)
        self.draw_chosen()

    def combine(self) -> None:
        chosen = [g for g in self.groups if id(g) in self.selected]
        if len(chosen) < 2:
            return
        first = chosen[0]
        for g in chosen[1:]:
            first.indexes.extend(g.indexes)
            self.groups.remove(g)
        first.indexes.sort()
        self.selected = set()
        self.draw_chosen()

    def split(self, g: Group) -> None:
        assert self.picked is not None
        at = self.groups.index(g)
        self.groups[at : at + 1] = [
            Group(PurePosixPath(self.picked.files[i][0]).stem, [i]) for i in g.indexes
        ]
        self.selected.discard(id(g))
        self.draw_chosen()

    def drop_file(self, g: Group, index: int) -> None:
        if index in g.indexes:
            g.indexes.remove(index)
        self.draw_chosen()

    def clear(self) -> None:
        if self.picked is not None:
            ui.run_javascript(f"EchoBookUpload.forget({json.dumps(self.picked.selection)})")
        self.picked = None
        self.groups = []
        self.chosen.clear()

    async def upload(self) -> None:
        picked = self.picked
        if picked is None:
            return
        groups = [g for g in self.groups if g.indexes]
        repo_id = uuid.UUID(str(self.repo.value))
        self.chosen.clear()
        self.picked = None
        self.groups = []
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
        """The user's uploads that never finished. Those with every byte in are finished now
        (the page that sent them may have closed before it could); the rest can be resumed."""
        page = await fetch(self.api.ingest_items(status="uploading", limit=50))
        if page is None:
            return
        mine = [item for item in page.items if item.uploader_id == me_id]
        whole = [i for i in mine if i.total_size > 0 and i.received >= i.total_size]
        for item in whole:
            detail = await fetch(self.api.ingest_item(item.id))
            if detail is None:
                continue
            with self.uploads:
                finishing = UploadCard(self, detail, None, [])
            self.cards[detail.id] = finishing
            await finishing.complete()
        done = {i.id for i in whole}
        mine = [i for i in mine if i.id not in done]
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
        """Match the files picked again to the upload's files."""
        self.resuming = None
        indexes = match_files(item, picked)
        if isinstance(indexes, str):
            ui.notify(
                f"These aren't the files of {item.name}: {indexes}.",
                type="warning",
                multi_line=True,
            )
            return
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


def match_files(item: IngestItemDetail, picked: Picked) -> list[int] | str:
    """For each of an upload's files (by position), the index of the same file among those
    picked again, or what's wrong. Folders often hold files of the same name (desc.txt,
    cover.jpg in each book's folder), so a file matches by its whole path first, then by the
    end of its path (the server may have shortened it), and only by name and size when that is
    unambiguous. No picked file is used twice."""
    used: set[int] = set()
    indexes: list[int] = []
    for f in sorted(item.files, key=lambda f: f.position):
        want = [p for p in f.path.casefold().split("/") if p]
        candidates = [
            i for i, (_, size) in enumerate(picked.files) if size == f.size and i not in used
        ]

        def parts(i: int) -> list[str]:
            return [p for p in picked.files[i][0].casefold().split("/") if p]

        exact = [i for i in candidates if parts(i) == want]
        suffix = [i for i in candidates if parts(i)[-len(want) :] == want]
        named = [i for i in candidates if parts(i)[-1:] == want[-1:]]
        found = next((m for m in (exact, suffix, named) if len(m) == 1), None)
        if found is None:
            missing = not (exact or suffix or named)
            return f"{f.path} is {'missing' if missing else 'ambiguous'}"
        used.add(found[0])
        indexes.append(found[0])
    return indexes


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
