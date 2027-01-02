"""The review queue as a fast list: select many and approve or reject them at once, quick
approve, inline edits and keys. Against a real server whose own worker runs the ingest jobs."""

import asyncio
import uuid
from typing import Any

import pytest
from nicegui import ui
from nicegui.testing.user import User

from echobook_web.api import EchoBookApi

from . import books
from .test_library import Library, add_book, send, wait_item
from .test_pages import sign_in


@pytest.fixture
async def shelf(admin: EchoBookApi) -> Library:
    location = (await admin.storage())[0]
    return Library(admin, await admin.create_repo("Fiction", location.id))


async def queue(api: EchoBookApi, repo_id: uuid.UUID, count: int) -> list[uuid.UUID]:
    """`count` distinct books, waiting for review, oldest first."""
    ids = []
    for n in range(count):
        data = books.epub(title=f"Volume {n:02d}", isbn=f"test-{n}")
        ids.append(await send(api, repo_id, [(f"v{n}.epub", data)]))
    for item_id in ids:
        await wait_item(api, item_id, "needs_review")
    return ids


def text(web: User, marker: str) -> str:
    (element,) = web.find(marker=marker).elements
    return str(element.text if hasattr(element, "text") else element.props.get("label", ""))


async def shows(web: User, marker: str, expected: str, seconds: float = 20) -> None:
    async def check() -> bool:
        try:
            return text(web, marker) == expected
        except (AssertionError, ValueError):
            return False

    for _ in range(int(seconds / 0.05)):
        if await check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{marker} never showed {expected!r}")


def press(web: User, key: str, shift: bool = False) -> None:
    args: dict[str, Any] = {
        "action": "keydown",
        "repeat": False,
        "altKey": False,
        "ctrlKey": False,
        "metaKey": False,
        "shiftKey": shift,
        "key": key,
        "code": f"Key{key.upper()}" if len(key) == 1 else key,
        "location": 0,
    }
    web.find(kind=ui.keyboard).trigger("key", args)


async def jobs_done(api: EchoBookApi, item_ids: list[uuid.UUID]) -> None:
    """Wait for the organise jobs themselves (items change status before the job ends)."""
    for item_id in item_ids:
        item = await wait_item(api, item_id, "done", seconds=90)
        assert item.job_id is not None
        for _ in range(600):
            if (await api.job(item.job_id)).finished:
                break
            await asyncio.sleep(0.05)


async def test_select_high_confidence_and_approve_with_conflicts(web: User, shelf: Library) -> None:
    api, repo = shelf.admin, shelf.repo
    await add_book(api, repo.id, [("left.epub", books.epub())])
    ids = await queue(api, repo.id, 22)
    dupe = await send(api, repo.id, [("again.epub", books.epub())])
    await wait_item(api, dupe, "needs_review")

    await sign_in(web)
    await web.open("/review")
    await shows(web, "waiting", "23 waiting")
    await web.should_see("Volume 00")
    await web.should_see(marker=f"duplicate-{dupe}")
    await web.should_see(marker="key-hint")
    await web.should_see(marker=f"quick-approve-{ids[0]}")

    web.find(marker="select-quick").click()
    await shows(web, "selected-count", "22 selected")
    assert web.find(marker=f"select-{dupe}").elements.pop().value is False
    web.find(marker="select-all").click()
    await shows(web, "selected-count", "23 selected")
    web.find(marker="select-none").click()
    await shows(web, "selected-count", "Select uploads to review them together")
    web.find(marker="select-quick").click()
    await shows(web, "selected-count", "22 selected")

    # Someone else handles two of them meanwhile.
    await api.approve(ids[0])
    await api.reject(ids[1])

    web.find(marker="bulk-approve").click()
    await shows(web, "confirm-question", "Approve 22 uploads into the library?")
    web.find(marker="bulk-confirm").click()
    await shows(web, "bulk-summary", "20 approved · 2 already handled", seconds=30)
    await web.should_see(marker=f"bulk-result-{ids[0]}")
    await web.should_see(marker=f"bulk-result-{ids[1]}")
    await shows(web, "waiting", "1 waiting")

    # One summary for the whole batch, from the jobs feed.
    await shows(web, "batch-text", "Added 20 of 20 to the library", seconds=90)
    await jobs_done(api, [ids[0], *ids[2:]])
    assert (await api.ingest_item(dupe)).status == "needs_review"


async def test_keys_quick_approve_inline_edit_and_bulk_reject(web: User, shelf: Library) -> None:
    api, repo = shelf.admin, shelf.repo
    ids = await queue(api, repo.id, 21)
    await sign_in(web)
    await web.open("/review")
    await shows(web, "waiting", "21 waiting")

    press(web, "j")  # the first row
    press(web, "x")
    await shows(web, "selected-count", "1 selected")
    press(web, "j")
    press(web, "x")
    await shows(web, "selected-count", "2 selected")
    press(web, "k")
    press(web, "x")  # the first again: off
    await shows(web, "selected-count", "1 selected")
    assert web.find(marker=f"select-{ids[1]}").elements.pop().value is True

    press(web, "a")  # approve the first, then on to the second
    await wait_item(api, ids[0], "approved", "organizing", "done")
    await shows(web, "batch-text", "Added 1 of 1 to the library", seconds=60)

    press(web, "e")  # edit the second inline, then approve it from there
    await web.should_see(marker=f"edit-approve-{ids[1]}")
    web.find(marker="meta-title").clear().type("A Better Title")
    web.find(marker=f"edit-approve-{ids[1]}").click()
    done = await wait_item(api, ids[1], "approved", "organizing", "done")
    assert done.proposed is not None and done.proposed.title == "A Better Title"
    await shows(web, "selected-count", "Select uploads to review them together")

    press(web, "j")
    press(web, "x")
    press(web, "A", shift=True)  # approve the selected: asks first
    await shows(web, "confirm-question", "Approve 1 upload into the library?")
    web.find(marker="bulk-cancel").click()
    await shows(web, "selected-count", "1 selected")

    web.find(marker="select-all").click()
    await shows(web, "selected-count", "19 selected")
    web.find(marker="bulk-reject").click()
    await shows(
        web, "confirm-question", "Reject 19 uploads? Their files are deleted from the server."
    )
    web.find(marker="bulk-confirm").click()
    await shows(web, "bulk-summary", "19 rejected", seconds=30)
    await web.should_see("Nothing is waiting for review.")
    for item_id in ids[2:]:
        assert (await api.ingest_item(item_id)).status == "rejected"
    await jobs_done(api, ids[:2])
