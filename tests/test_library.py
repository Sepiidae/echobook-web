"""Uploading, reviewing and browsing books: the API client, the /media and /transfer routes and
the pages, against a real server (the ingest branch) whose own worker runs the identify,
organise and move jobs."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

import httpx2
import pytest
from nicegui import core
from nicegui.testing.user import User

from echobook_web.api import (
    ApiError,
    BookMetadata,
    EchoBookApi,
    IngestItemDetail,
    IngestStatus,
    Repo,
    UploadConflict,
)
from echobook_web.media import disposition, filename_of, safe_type

from . import books
from .test_pages import notified, sign_in

BOB_PASSWORD = "bob password 123"


async def wait_item(
    api: EchoBookApi, item_id: uuid.UUID, *statuses: IngestStatus, seconds: float = 30
) -> IngestItemDetail:
    deadline = time.monotonic() + seconds
    while True:
        item = await api.ingest_item(item_id)
        if item.status in statuses:
            return item
        if time.monotonic() > deadline:
            raise AssertionError(f"item stuck at {item.status}: {item.error}")
        await asyncio.sleep(0.05)


async def eventually(check: Callable[[], bool], what: str, seconds: float = 20) -> None:
    for _ in range(int(seconds / 0.05)):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


async def send(
    api: EchoBookApi, repo_id: uuid.UUID, files: list[tuple[str, bytes]], name: str = ""
) -> uuid.UUID:
    """Upload through the API client, in small chunks, and complete."""
    item = await api.create_upload(repo_id, name, [(p, len(d)) for p, d in files])
    for position, (_, data) in enumerate(files):
        for offset in range(0, len(data), 7000):
            await api.put_chunk(item.id, position, offset, data[offset : offset + 7000])
    await api.complete_upload(item.id)
    return item.id


async def add_book(
    api: EchoBookApi, repo_id: uuid.UUID, files: list[tuple[str, bytes]], name: str = ""
) -> uuid.UUID:
    item_id = await send(api, repo_id, files, name)
    await wait_item(api, item_id, "needs_review")
    await api.approve(item_id)
    done = await wait_item(api, item_id, "done")
    assert done.book_id is not None
    return done.book_id


@dataclass
class Library:
    admin: EchoBookApi
    repo: Repo


@pytest.fixture
async def library(admin: EchoBookApi) -> Library:
    location = (await admin.storage())[0]
    return Library(admin, await admin.create_repo("Fiction", location.id))


@pytest.fixture
async def bob(admin: EchoBookApi, server_url: str) -> AsyncIterator[EchoBookApi]:
    await admin.create_user("bob", BOB_PASSWORD, display_name="Bob")
    async with EchoBookApi(server_url, device_name="pytest") as api:
        await api.login("bob", BOB_PASSWORD)
        yield api


@pytest.fixture
async def anonymous_browser() -> AsyncIterator[httpx2.AsyncClient]:
    """Another browser on the web client, with no session."""
    transport = httpx2.ASGITransport(core.app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


# -- API client --------------------------------------------------------------------------------


async def test_upload_resume_review_and_browse_with_the_client(library: Library) -> None:
    api, repo = library.admin, library.repo
    data = books.epub()
    item = await api.create_upload(repo.id, "", [("Left Hand.epub", len(data))])
    assert item.status == "uploading" and item.chunk_bytes > 0
    assert [(f.position, f.received) for f in item.files] == [(0, 0)]
    assert (await api.put_chunk(item.id, 0, 0, data[:1000])).received == 1000
    # The connection dropped after the server got the chunk: resending it is refused with the
    # offset to carry on from.
    with pytest.raises(UploadConflict) as conflict:
        await api.put_chunk(item.id, 0, 0, data[:1000])
    assert conflict.value.offset == 1000 and conflict.value.status == 409
    resumed = await api.ingest_item(item.id)
    offset = resumed.files[0].received

    async def rest() -> AsyncIterator[bytes]:  # streamed, as the /transfer route does
        for start in range(offset, len(data), 512):
            yield data[start : start + 512]

    done = await api.put_chunk(item.id, 0, offset, rest(), len(data) - offset)
    assert done.complete
    completed = await api.complete_upload(item.id)
    assert completed.job_id is not None

    found = await wait_item(api, item.id, "needs_review")
    assert found.proposed is not None and found.proposed.title == "The Left Hand of Darkness"
    assert found.confidence and found.has_cover and found.detected
    queue = await api.ingest_items(status="needs_review", repo_id=repo.id)
    assert [i.id for i in queue.items] == [item.id] and queue.total == 1

    edited = found.proposed.model_copy(update={"subtitle": "A Novel"})
    assert (await api.edit_proposal(item.id, edited)).proposed == edited
    approved = await api.approve(item.id)
    assert approved.status in ("approved", "organizing", "done")
    with pytest.raises(ApiError) as again:
        await api.approve(item.id)
    assert again.value.status == 409
    book_id = (await wait_item(api, item.id, "done")).book_id
    assert book_id is not None

    page = await api.books(repo.id)
    assert [b.title for b in page.items] == ["The Left Hand of Darkness"] and page.total == 1
    book = await api.book(book_id)
    assert book.subtitle == "A Novel" and book.formats == ["epub"]
    assert [p.name for p in book.people("narrator")] == ["George Guidall"]
    assert book.series is not None and book.series.name == "Hainish Cycle"
    authors = await api.authors(repo.id, role="author")
    assert [a.name for a in authors.items] == ["Ursula K. Le Guin"]
    series = await api.series(repo.id)
    assert [(s.name, s.books) for s in series.items] == [("Hainish Cycle", 1)]
    assert (await api.books(repo.id, format="mp3")).total == 0
    assert (await api.books(repo.id, author_id=authors.items[0].id)).total == 1
    assert (await api.books(repo.id, q="darkness")).total == 1

    changed = await api.update_book(book_id, BookMetadata(title="Left Hand"), move_files=False)
    assert changed.title == "Left Hand" and changed.move_job_id is None
    await api.delete_book(book_id)
    with pytest.raises(ApiError) as gone:
        await api.book(book_id)
    assert gone.value.status == 404


async def test_quota_is_a_413(library: Library) -> None:
    api = library.admin
    location = (await api.storage())[0]
    await api.update_storage(location.id, quota_bytes=1000)
    with pytest.raises(ApiError) as refused:
        await api.create_upload(library.repo.id, "", [("big.epub", 5000)])
    assert refused.value.status == 413


def test_media_headers_are_safe() -> None:
    assert safe_type("text/html") == "application/octet-stream"
    assert safe_type("image/svg+xml") == "application/octet-stream"
    assert safe_type("audio/mpeg") == "audio/mpeg"
    assert disposition("a.mp3", "audio/mpeg").startswith("inline;")
    assert disposition("a.mp3", "audio/mpeg", attachment=True).startswith("attachment;")
    assert disposition("x.html", "application/octet-stream").startswith("attachment;")
    tricky = disposition('../"évil"\r\n.epub', "application/epub+zip")
    assert "\r" not in tricky and "\n" not in tricky and '"évil"' not in tricky
    assert filename_of("inline; filename=\"a.mp3\"; filename*=UTF-8''%C3%A9.mp3") == "é.mp3"
    assert filename_of(None) == "download"


# -- upload page -------------------------------------------------------------------------------


async def test_upload_page_streams_chunks_and_resumes(web: User, library: Library) -> None:
    api = library.admin
    data = books.epub()
    await sign_in(web)
    await web.open("/upload")
    await web.should_see("Drop ebooks, audiobooks or folders here")
    # The browser offers the picked files...
    web.find(marker="upload-zone").trigger(
        "eb-files", [{"selection": "1", "files": [{"path": "Left Hand.epub", "size": len(data)}]}]
    )
    await web.should_see("1 file")
    web.find(marker="start-upload").click()
    page = None
    for _ in range(100):
        page = await api.ingest_items(status="uploading")
        if page.items:
            break
        await asyncio.sleep(0.05)
    assert page is not None and len(page.items) == 1
    item_id = page.items[0].id
    await web.should_see(marker=f"upload-{item_id}")

    # ...and then, as upload.js does, sends chunks to /transfer with the session cookie.
    http = web.http_client
    url = f"/transfer/ingest/{item_id}/files/0"
    header = {"X-EchoBook-Upload": "1", "Content-Type": "application/octet-stream"}
    refused = await http.put(f"{url}?offset=0", content=data[:1000])
    assert refused.status_code == 403  # not from the upload page
    first = await http.put(f"{url}?offset=0", content=data[:1000], headers=header)
    assert first.status_code == 200 and first.json()["received"] == 1000
    assert first.headers["x-content-type-options"] == "nosniff"
    # The connection drops; the retry resends the same chunk, and is told where to carry on.
    stale = await http.put(f"{url}?offset=0", content=data[:1000], headers=header)
    assert stale.status_code == 409 and stale.headers["upload-offset"] == "1000"
    state = (await http.get(f"/transfer/ingest/{item_id}")).json()
    assert state["status"] == "uploading" and state["files"][0]["received"] == 1000
    web.find(marker="upload-zone").trigger(
        "eb-upload", [{"item": str(item_id), "state": "retrying", "message": "offline"}]
    )
    await web.should_see("trying again")
    web.find(marker="upload-zone").trigger(
        "eb-upload", [{"item": str(item_id), "state": "stalled", "message": "offline"}]
    )
    await web.should_see(marker=f"resume-{item_id}")
    web.find(marker=f"resume-{item_id}").click()
    rest = await http.put(f"{url}?offset=1000", content=data[1000:], headers=header)
    assert rest.status_code == 200 and rest.json()["received"] == len(data)
    web.find(marker="upload-zone").trigger(
        "eb-upload",
        [{"item": str(item_id), "state": "progress", "position": 0, "received": len(data)}],
    )
    await web.should_see(f"{len(data) / 1000:.1f} KB of {len(data) / 1000:.1f} KB")
    web.find(marker="upload-zone").trigger("eb-upload", [{"item": str(item_id), "state": "sent"}])
    await web.should_see("Identifying", retries=100)
    await web.should_see("Ready for review.", retries=300)
    await web.should_see(marker=f"review-link-{item_id}")


async def test_upload_page_shows_quota_and_format_errors(web: User, library: Library) -> None:
    api = library.admin
    location = (await api.storage())[0]
    await api.update_storage(location.id, quota_bytes=1000)
    await sign_in(web)
    await web.open("/upload")
    await web.should_see("Drop ebooks, audiobooks or folders here")
    web.find(marker="upload-zone").trigger(
        "eb-files", [{"selection": "1", "files": [{"path": "huge.epub", "size": 50_000}]}]
    )
    web.find(marker="start-upload").click()
    await web.should_see(marker="upload-refused", retries=100)
    await web.should_see("Too large")
    await notified(web, "huge.epub: Too large")

    # Not a book at all: the identify job says so, and the page shows it.
    await api.update_storage(location.id, clear_quota=True)
    junk = b"<html><script>alert(1)</script></html>"
    web.find(marker="upload-zone").trigger(
        "eb-files", [{"selection": "2", "files": [{"path": "book.epub", "size": len(junk)}]}]
    )
    web.find(marker="start-upload").click()
    page = None
    for _ in range(100):
        page = await api.ingest_items(status="uploading")
        if page.items:
            break
        await asyncio.sleep(0.05)
    assert page is not None and page.items
    item_id = page.items[0].id
    header = {"X-EchoBook-Upload": "1"}
    sent = await web.http_client.put(
        f"/transfer/ingest/{item_id}/files/0?offset=0", content=junk, headers=header
    )
    assert sent.status_code == 200
    web.find(marker="upload-zone").trigger("eb-upload", [{"item": str(item_id), "state": "sent"}])
    await web.should_see("couldn't use this upload", retries=300)
    await web.should_see("format")
    web.find(marker=f"discard-{item_id}").click()
    await notified(web, "Discarded")
    assert (await api.ingest_item(item_id)).status == "rejected"


async def test_folder_of_mp3s_is_one_book(web: User, library: Library) -> None:
    await sign_in(web)
    await web.open("/upload")
    files = [
        {"path": "The Hobbit/01.mp3", "size": 100},
        {"path": "The Hobbit/02.mp3", "size": 120},
        {"path": "notes.epub", "size": 10},
    ]
    web.find(marker="upload-zone").trigger("eb-files", [{"selection": "1", "files": files}])
    await web.should_see("3 files")
    await web.should_see("2 books")
    web.find(marker="start-upload").click()
    for _ in range(100):
        uploading = (await library.admin.ingest_items(status="uploading")).items
        if len(uploading) == 2:
            break
        await asyncio.sleep(0.05)
    assert sorted(i.name for i in uploading) == ["The Hobbit", "notes.epub"]
    hobbit = next(i for i in uploading if i.name == "The Hobbit")
    assert [f.path for f in (await library.admin.ingest_item(hobbit.id)).files] == [
        "The Hobbit/01.mp3",
        "The Hobbit/02.mp3",
    ]
    # Cancelling gives the upload up on the server.
    web.find(marker=f"cancel-{hobbit.id}").click()
    await web.should_see("Cancel the upload of The Hobbit?")
    web.find("Cancel upload").click()
    await notified(web, "Upload cancelled")
    assert (await library.admin.ingest_item(hobbit.id)).status == "rejected"


async def uploading(api: EchoBookApi, count: int) -> list[IngestItemDetail]:
    """Wait until `count` uploads are under way, and return them (oldest first)."""
    for _ in range(200):
        items = (await api.ingest_items(status="uploading")).items
        if len(items) >= count:
            return [await api.ingest_item(i.id) for i in items]
        await asyncio.sleep(0.05)
    raise AssertionError(f"expected {count} uploads")


# A synthetic copy of an author's "The Martian" folder: an ebook folder and an audiobook folder
# with the same extras in both, plus macOS litter. Sizes are small; only the layout matters.
MARTIAN = [
    ("The Martian/Book 1 - The Martian/The Martian.epub", 500),
    ("The Martian/Book 1 - The Martian/cover.jpg", 40),
    ("The Martian/Book 1 - The Martian/desc.txt", 30),
    ("The Martian/Book 1 - The Martian/book.opf", 20),
    ("The Martian/Book 1 - The Martian/metadata.json", 12),
    ("The Martian/The Martian/The Martian.m4b", 900),
    ("The Martian/The Martian/cover.jpg", 40),
    ("The Martian/The Martian/desc.txt", 31),
    ("The Martian/The Martian/book.opf", 21),
    ("The Martian/The Martian/reader.txt", 14),
    ("The Martian/The Martian/The Martian.cue", 15),
    ("The Martian/The Martian/metadata.json", 13),
    ("The Martian/The Martian/._metadata.json", 4096),
    ("The Martian/.DS_Store", 6148),
    ("The Martian/The Martian/Icon\r", 0),
]


def offer(web: User, files: list[tuple[str, int]], selection: str = "1") -> None:
    web.find(marker="upload-zone").trigger(
        "eb-files",
        [{"selection": selection, "files": [{"path": p, "size": n} for p, n in files]}],
    )


async def test_a_chosen_folder_is_grouped_into_its_books(web: User, library: Library) -> None:
    await sign_in(web)
    await web.open("/upload")
    offer(web, MARTIAN)
    await web.should_see("12 files")
    await web.should_see("2 books")
    await web.should_see("Left out (3)")
    await notified(web, "Empty files can't be uploaded")
    web.find(marker="left-out").click()
    await web.should_see("The Martian/.DS_Store: hidden or system file")

    # Combine the two proposed books, then split the result, then start again.
    web.find(marker="select-0").click()
    web.find(marker="select-1").click()
    web.find(marker="combine").click()
    await web.should_see("1 book")
    web.find(marker="split-0").click()
    await web.should_see("12 books")
    offer(web, MARTIAN, "2")
    await web.should_see("2 books")
    # Remove one file from the audiobook.
    web.find(marker="files-1").click()
    web.find(marker="remove-file-9").click()  # reader.txt
    await web.should_see("11 files")

    web.find(marker="start-upload").click()
    items = await uploading(library.admin, 2)
    by_name = {i.name: [f.path for f in i.files] for i in items}
    assert by_name == {
        "Book 1 - The Martian": [p for p, _ in MARTIAN[0:5]],
        "The Martian": [p for p, _ in MARTIAN[5:12] if not p.endswith("reader.txt")],
    }


async def test_a_file_that_fails_shows_retry_and_remove(web: User, library: Library) -> None:
    api = library.admin
    data = books.epub()
    await sign_in(web)
    await web.open("/upload")
    files = [("Book/book.epub", len(data)), ("Book/cover.jpg", 30), ("Book/desc.txt", 20)]
    offer(web, files)
    await web.should_see("1 book")
    web.find(marker="start-upload").click()
    (item,) = await uploading(api, 1)
    await web.should_see(marker=f"upload-{item.id}")
    zone = web.find(marker="upload-zone")
    failure = "can't read the file (NotReadableError)"
    zone.trigger(
        "eb-upload",
        [{"item": str(item.id), "state": "file-error", "position": 1, "message": failure}],
    )
    zone.trigger("eb-upload", [{"item": str(item.id), "state": "incomplete", "failed": 1}])
    await web.should_see("Not sent: Can't read the file (NotReadableError)")
    await web.should_see("1 file couldn't be sent")
    await web.should_see(marker=f"retry-{item.id}-1")

    # Remove starts the book again without that file.
    web.find(marker=f"remove-{item.id}-1").click()
    await web.should_see("Leave Book/cover.jpg out of Book?")
    web.find("Remove file").click()
    for _ in range(200):
        if (await api.ingest_item(item.id)).status == "rejected":
            break
        await asyncio.sleep(0.05)
    (again,) = await uploading(api, 1)
    assert again.id != item.id
    assert [f.path for f in again.files] == ["Book/book.epub", "Book/desc.txt"]
    await web.should_see(marker=f"upload-{again.id}")


async def test_the_browser_finishes_an_upload_itself(web: User, library: Library) -> None:
    data = books.epub()
    await sign_in(web)
    await web.open("/upload")
    offer(web, [("Left Hand.epub", len(data))])
    web.find(marker="start-upload").click()
    (item,) = await uploading(library.admin, 1)
    await web.should_see(marker=f"upload-{item.id}")
    http = web.http_client
    header = {"X-EchoBook-Upload": "1"}
    sent = await http.put(
        f"/transfer/ingest/{item.id}/files/0?offset=0", content=data, headers=header
    )
    assert sent.status_code == 200
    url = f"/transfer/ingest/{item.id}/complete"
    assert (await http.post(url)).status_code == 403  # not from the upload page
    done = await http.post(url, headers=header)
    assert done.status_code == 200 and done.json()["status"] == "identifying"
    assert done.json()["job_id"]
    again = await http.post(url, headers=header)  # finishing twice is harmless
    assert again.status_code == 200
    web.find(marker="upload-zone").trigger(
        "eb-upload", [{"item": str(item.id), "state": "completed"}]
    )
    await web.should_see("Ready for review.", retries=300)


async def test_finishing_refused_offers_try_again(web: User, library: Library) -> None:
    await sign_in(web)
    await web.open("/upload")
    offer(web, [("a.epub", 100)])
    web.find(marker="start-upload").click()
    (item,) = await uploading(library.admin, 1)
    # Nothing was sent, so the server refuses to finish.
    refused = await web.http_client.post(
        f"/transfer/ingest/{item.id}/complete", headers={"X-EchoBook-Upload": "1"}
    )
    assert refused.status_code == 409 and "0 of its 100 bytes" in refused.json()["detail"]
    web.find(marker="upload-zone").trigger(
        "eb-upload",
        [
            {
                "item": str(item.id),
                "state": "error",
                "stage": "complete",
                "status": 409,
                "message": refused.json()["detail"],
            }
        ],
    )
    await web.should_see("0 of its 100 bytes")
    await web.should_see(marker=f"complete-{item.id}")


async def test_the_page_finishes_uploads_that_have_every_byte(web: User, library: Library) -> None:
    api = library.admin
    data = books.epub()
    whole = await api.create_upload(library.repo.id, "Whole", [("whole.epub", len(data))])
    await api.put_chunk(whole.id, 0, 0, data)
    part = await api.create_upload(library.repo.id, "Part", [("part.epub", len(data))])
    await api.put_chunk(part.id, 0, 0, data[:100])
    await sign_in(web)
    await web.open("/upload")
    await web.should_see(marker=f"upload-{whole.id}")
    await web.should_see("Ready for review.", retries=300)
    assert (await api.ingest_item(whole.id)).status == "needs_review"
    # The one still missing bytes waits to be resumed.
    await web.should_see(marker=f"unfinished-{part.id}")
    assert (await api.ingest_item(part.id)).status == "uploading"


# -- review pages ------------------------------------------------------------------------------


async def test_review_edit_then_approve_and_the_book_appears(web: User, library: Library) -> None:
    api, repo = library.admin, library.repo
    item_id = await send(api, repo.id, [("left.epub", books.epub())])
    await wait_item(api, item_id, "needs_review")
    await sign_in(web)
    await web.open("/review")
    await web.should_see(marker="badge-/review")  # the drawer counts what waits
    await web.should_see("The Left Hand of Darkness")
    await web.should_see("High confidence")
    await web.open(f"/review/{item_id}")
    await web.should_see("What the server found")
    await web.should_see("Ursula K. Le Guin")
    web.find(marker="meta-title").clear().type("The Left Hand")
    web.find(marker="save-proposal").click()
    await notified(web, "Changes saved")
    saved = await api.ingest_item(item_id)
    assert saved.proposed is not None and saved.proposed.title == "The Left Hand"

    web.find(marker="approve").click()
    await notified(web, "Approved")
    await web.should_see("Adding to the library", retries=100)
    await web.should_see(marker="open-book", retries=300)
    book_id = (await api.ingest_item(item_id)).book_id
    assert book_id is not None
    await web.open(f"/library/{repo.id}")
    await web.should_see("The Left Hand")
    await web.should_see(marker=f"book-{book_id}")


async def test_review_reject(web: User, library: Library) -> None:
    api = library.admin
    item_id = await send(api, library.repo.id, [("left.epub", books.epub())])
    await wait_item(api, item_id, "needs_review")
    await sign_in(web)
    await web.open(f"/review/{item_id}")
    web.find(marker="reject").click()
    await web.should_see("Reject this upload?")
    web.find("Reject upload").click()
    await notified(web, "Rejected")
    await web.should_see("This upload is rejected.")
    assert (await api.ingest_item(item_id)).status == "rejected"
    await web.open("/review")
    await web.should_see("Nothing is waiting for review.")


async def test_a_second_approver_is_told_someone_got_there_first(
    web: User, library: Library
) -> None:
    api = library.admin
    item_id = await send(api, library.repo.id, [("left.epub", books.epub())])
    await wait_item(api, item_id, "needs_review")
    await sign_in(web)
    await web.open(f"/review/{item_id}")
    await web.should_see(marker="approve")
    await api.approve(item_id)  # someone else, in another session, is quicker
    web.find(marker="approve").click()
    await notified(web, "Someone else got there first")
    await web.should_not_see(marker="approve")
    assert (await api.ingest_item(item_id)).status in ("approved", "organizing", "done")


async def test_approve_into_an_existing_book(web: User, library: Library) -> None:
    api, repo = library.admin, library.repo
    book_id = await add_book(api, repo.id, [("left.epub", books.epub())])
    files = [("Left Hand/01.mp3", books.mp3()), ("Left Hand/02.mp3", books.mp3(120))]
    item_id = await send(api, repo.id, files, "Left Hand")
    await wait_item(api, item_id, "needs_review")
    await sign_in(web)
    await web.open(f"/review/{item_id}")
    web.find(marker="approve-into").click()
    web.find(marker="book-search").clear().type("darkness")
    web.find(marker="search-books").click()
    await web.should_see(marker=f"choose-{book_id}", retries=50)
    web.find(marker=f"choose-{book_id}").click()
    await notified(web, "Approved into The Left Hand of Darkness")
    await wait_item(api, item_id, "done")
    assert set((await api.book(book_id)).formats) == {"epub", "mp3"}


# -- library pages -----------------------------------------------------------------------------


async def test_browse_filter_and_book_page(web: User, library: Library) -> None:
    api, repo = library.admin, library.repo
    left = await add_book(api, repo.id, [("left.epub", books.epub())])
    hobbit_files = [
        ("The Hobbit/01 An Unexpected Party.mp3", books.mp3(100)),
        ("The Hobbit/02 Roast Mutton.mp3", books.mp3(120)),
    ]
    hobbit = await add_book(api, repo.id, hobbit_files, "The Hobbit")
    await sign_in(web)
    await web.should_see(marker=f"library-{repo.id}")  # the home page lists the libraries
    await web.open(f"/library/{repo.id}")
    await web.should_see("2 books")
    await web.should_see(marker=f"book-{left}")
    await web.should_see(marker=f"book-{hobbit}")

    format_filter = next(iter(web.find(marker="filter-format").elements))
    with web:
        format_filter.value = "mp3"  # type: ignore[attr-defined]
    await web.should_see("1 book")
    await web.should_not_see(marker=f"book-{left}")
    with web:
        format_filter.value = ""  # type: ignore[attr-defined]
    await web.should_see("2 books")
    web.find(marker="search").type("darkness").trigger("keydown.enter")
    await web.should_see("1 book")
    await web.should_see(marker=f"book-{left}")
    await web.should_not_see(marker=f"book-{hobbit}")
    web.find(marker="layout").elements.pop().value = False  # type: ignore[attr-defined]
    await web.should_see(marker=f"book-{left}")

    author = (await api.authors(repo.id, q="Le Guin")).items[0]
    await web.open(f"/library/{repo.id}?author={author.id}")
    await web.should_see("1 book")
    await web.open(f"/library/{repo.id}/authors")
    await web.should_see("Ursula K. Le Guin")
    await web.should_see(marker=f"author-{author.id}")
    await web.open(f"/library/{repo.id}/series")
    await web.should_see("Hainish Cycle")

    await web.open(f"/books/{left}")
    await web.should_see("The Left Hand of Darkness")
    await web.should_see("George Guidall")
    await web.should_see("Hainish Cycle #4")
    await web.should_see("A classic.")
    await web.should_see(marker="read")
    await web.should_not_see(marker="listen")
    await web.should_not_see(marker="player")

    await web.open(f"/books/{hobbit}")
    await web.should_see(marker="listen")
    await web.should_not_see(marker="read")
    await web.should_see(marker="player")
    await web.should_see("An Unexpected Party")
    await web.should_see("Roast Mutton")
    await web.should_see(marker="forward-30")
    await web.should_see(marker="speed")
    web.find(marker="back-30").click()


async def test_edit_book_moves_files_with_progress(web: User, library: Library) -> None:
    api, repo = library.admin, library.repo
    book_id = await add_book(api, repo.id, [("left.epub", books.epub())])
    before = (await api.book(book_id)).folder
    await sign_in(web)
    await web.open(f"/books/{book_id}")
    web.find(marker="edit-book").click()
    await web.should_see("Edit book")
    web.find(marker="meta-title").clear().type("Left Hand")
    web.find(marker="save-book").click()
    await notified(web, "Saved")
    await web.should_see("Moving files", retries=100)
    await web.should_see("Left Hand")
    for _ in range(200):
        book = await api.book(book_id)
        if book.status == "ready" and book.folder != before:
            break
        await asyncio.sleep(0.05)
    assert book.title == "Left Hand" and book.folder != before


async def test_delete_book_asks_in_the_page(web: User, library: Library) -> None:
    api, repo = library.admin, library.repo
    book_id = await add_book(api, repo.id, [("left.epub", books.epub())])
    await sign_in(web)
    await web.open(f"/books/{book_id}")
    web.find(marker="delete-book").click()
    await web.should_see("Delete The Left Hand of Darkness?")
    web.find("Delete book").click()
    await notified(web, "The Left Hand of Darkness deleted")
    with pytest.raises(ApiError) as gone:
        await api.book(book_id)
    assert gone.value.status == 404


async def test_readers_cannot_edit_or_delete(web: User, library: Library, bob: EchoBookApi) -> None:
    api, repo = library.admin, library.repo
    book_id = await add_book(api, repo.id, [("left.epub", books.epub())])
    await api.add_share(repo.id, username="bob", permission="read")
    await sign_in(web, "bob", BOB_PASSWORD, expect="Welcome, Bob")
    await web.open(f"/books/{book_id}")
    await web.should_see("The Left Hand of Darkness")
    await web.should_not_see(marker="edit-book")
    await web.should_not_see(marker="delete-book")
    await web.open("/upload")
    await web.should_see("You can't add books to any repository yet.")


# -- media proxy -------------------------------------------------------------------------------


async def test_media_proxy_ranges_and_sessions(
    web: User, library: Library, bob: EchoBookApi, anonymous_browser: httpx2.AsyncClient
) -> None:
    api, repo = library.admin, library.repo
    data = books.mp3()
    book_id = await add_book(api, repo.id, [("Track.mp3", data)])
    book = await api.book(book_id)
    (audio,) = book.files
    url = f"/media/books/{book_id}/files/{audio.id}"
    await sign_in(web)

    part = await web.http_client.get(url, headers={"Range": "bytes=100-199"})
    assert part.status_code == 206
    assert part.content == data[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(data)}"
    assert part.headers["content-type"] == "audio/mpeg"
    assert part.headers["x-content-type-options"] == "nosniff"
    assert part.headers["content-disposition"].startswith("inline;")
    assert "sandbox" in part.headers["content-security-policy"]
    assert "private" in part.headers["cache-control"]
    whole = await web.http_client.get(url + "?download=true")
    assert whole.status_code == 200 and whole.content == data
    assert whole.headers["content-disposition"].startswith("attachment;")
    tail = await web.http_client.get(url, headers={"Range": "bytes=-10"})
    assert tail.status_code == 206 and tail.content == data[-10:]
    beyond = await web.http_client.get(url, headers={"Range": f"bytes={len(data) + 5}-"})
    assert beyond.status_code == 416
    same = await web.http_client.get(url, headers={"If-None-Match": f'"{audio.sha256}"'})
    assert same.status_code == 304

    epub_id = await add_book(api, repo.id, [("left.epub", books.epub())])
    epub = await api.book(epub_id)
    ebook = await web.http_client.get(f"/media/books/{epub_id}/files/{epub.files[0].id}")
    assert ebook.status_code == 200
    assert ebook.headers["content-disposition"].startswith("attachment;")  # not inline
    cover = await web.http_client.get(f"/media/books/{epub_id}/cover")
    assert cover.status_code == 200 and cover.headers["content-type"] == "image/jpeg"
    assert cover.headers["x-content-type-options"] == "nosniff"

    # No session: nothing.
    assert (await anonymous_browser.get(url)).status_code == 401
    assert (await anonymous_browser.get(f"/media/books/{epub_id}/cover")).status_code == 401
    # Another user's session uses that user's own token, which can't see the book.
    web.find(marker="sign-out").click()
    await web.should_see("Username or email", retries=50)
    assert (await web.http_client.get(url)).status_code == 401
    await sign_in(web, "bob", BOB_PASSWORD, expect="Welcome, Bob")
    assert (await web.http_client.get(url)).status_code == 404
    assert (await web.http_client.get(f"/media/books/{epub_id}/cover")).status_code == 404
    item_id = await send(api, repo.id, [("other.epub", books.epub(isbn="978-1-4028-9462-6"))])
    chunk = await web.http_client.put(
        f"/transfer/ingest/{item_id}/files/0?offset=0",
        content=b"x",
        headers={"X-EchoBook-Upload": "1"},
    )
    assert chunk.status_code == 404
    assert (await web.http_client.get(f"/transfer/ingest/{item_id}")).status_code == 404
    assert (await web.http_client.get(f"/media/ingest/{item_id}/cover")).status_code == 404


async def test_approver_who_is_not_the_uploader_follows_the_organise_job(
    web: User, library: Library, bob: EchoBookApi
) -> None:
    api, repo = library.admin, library.repo
    await api.add_share(repo.id, username="bob", permission="write")
    item_id = await send(bob, repo.id, [("left.epub", books.epub())])  # bob uploads
    await wait_item(bob, item_id, "needs_review")
    await sign_in(web)  # the administrator approves
    await web.open(f"/review/{item_id}")
    web.find(marker="approve").click()
    await notified(web, "Approved")
    item = await api.ingest_item(item_id)
    assert item.job_id is not None
    job = await api.job(item.job_id)  # the approver owns it, so the live feed works
    assert job.owner_user_id == (await api.me()).id
    await web.should_see(marker=f"job-watch-{item.job_id}", retries=100)
    await web.should_see("Job details", retries=200)  # drawn from the job's own stream
    await web.should_see(marker="open-book", retries=300)
    await web.should_not_see("can't be followed")
