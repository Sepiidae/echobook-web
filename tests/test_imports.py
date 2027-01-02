"""The Import pages: the wizard, preview and user mapping, sync and live progress, records,
errors (502, 409, folder imports for administrators only), and that credentials never come back.

A real server runs in this process (conftest.py); the source it imports from is the fake
Audiobookshelf in fake_sources.py, served by respx.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any

import pytest
from echobook_server.db import make_engine, make_sessionmaker
from echobook_server.services import jobs as job_service
from nicegui import app, ui
from nicegui.testing.user import User
from pydantic import SecretStr

from echobook_web.api import EchoBookApi, Repo
from echobook_web.importing import ImportKind, ImportsApi
from echobook_web.pages import imports as pages

from .conftest import Server
from .fake_sources import ABS, NEW_TOKEN, TOKEN, fake_abs
from .test_pages import notified, sign_in

ABS_KIND = ImportKind(
    kind="audiobookshelf",
    label="Audiobookshelf",
    url=True,
    username=False,
    credentials=["token"],
    required=[["token"]],
    admin_only=False,
)
KOMGA = ImportKind(
    kind="komga",
    label="Komga",
    url=True,
    username=True,
    credentials=["api_key", "password"],
    required=[["api_key", "password"]],
    admin_only=False,
)


# -- pure helpers ------------------------------------------------------------------------------


def test_needs_and_missing_follow_the_kind() -> None:
    assert pages.needs_text(ABS_KIND) == "Needs the API token."
    assert "the API key or the Password" in pages.needs_text(KOMGA)
    assert "goes with a username" in pages.needs_text(KOMGA)
    assert pages.missing(ABS_KIND, set()) == ["API token"]
    assert pages.missing(ABS_KIND, {"token"}) == []
    assert pages.missing(KOMGA, {"api_key"}) == []
    assert pages.missing(KOMGA, {"password"}) == ["Username (a password goes with one)"]
    folder = ImportKind(
        kind="calibre-library",
        label="Calibre library folder",
        url=False,
        username=False,
        credentials=[],
        required=[],
        admin_only=True,
    )
    assert pages.needs_text(folder) == "This source needs no sign-in."
    # A kind the server adds later still gets an icon and labels.
    assert pages.kind_icon("something-new") == pages.DEFAULT_ICON
    assert pages.credential_label("client_secret") == "Client secret"


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("", "Enter"),
        ("abs.example", "http"),
        ("ftp://abs.example", "http"),
        ("http://user:pw@abs.example", "sign-in"),
        ("http://abs.example/?a=1", "no ?"),
        ("http://abs.example:13378", None),
        ("https://abs.example/audiobookshelf/", None),
    ],
)
def test_url_problems(url: str, problem: str | None) -> None:
    found = pages.url_problem(url)
    assert (found is None) if problem is None else (problem in (found or ""))


def test_every_step_has_help() -> None:
    assert [key for key, _, _ in pages.STEPS] == [
        "source",
        "location",
        "credentials",
        "repo",
        "test",
        "preview",
        "start",
    ]
    for _, title, text in pages.STEPS:
        assert title and len(text) > 40
    assert pages.GUIDE_URL.endswith("docs/guide/importing.md")
    assert "Review" in pages.EXPLAINER and "progress" in pages.EXPLAINER


def test_credentials_are_secret_in_the_client() -> None:
    from echobook_web.importing import reveal

    secret = SecretStr(TOKEN)
    assert TOKEN not in repr({"token": secret})
    assert reveal({"token": secret, "password": None}) == {"token": TOKEN, "password": None}


# -- helpers -----------------------------------------------------------------------------------


async def repo_for(admin: EchoBookApi, name: str = "Audiobooks") -> Repo:
    location = (await admin.storage())[0]
    return await admin.create_repo(name, location.id)


def element(web: User, marker: str) -> Any:
    return next(iter(web.find(marker=marker).elements))


def no_secret_anywhere(web: User, *secrets: str) -> None:
    """Not in any element of the page (props, text, values), nor in NiceGUI storage."""
    for el in web.client.elements.values():
        blob = json.dumps(el._props, default=str) + str(getattr(el, "text", ""))
        blob += str(getattr(el, "value", ""))
        for secret in secrets:
            assert secret not in blob, f"a credential is in {type(el).__name__}"
    stored = json.dumps(
        {
            "user": {k: dict(v) for k, v in app.storage._users.items()},
            "general": dict(app.storage.general),
        },
        default=str,
    )
    for secret in secrets:
        assert secret not in stored, "a credential is in NiceGUI storage"


async def walk_to_test(web: User) -> None:
    """From /import/new to a tested Audiobookshelf connection."""
    await web.open("/import/new")
    await web.should_see("Step 1 of 7: Source")
    web.find(marker="kind-audiobookshelf").click()
    await web.should_see("Step 2 of 7: Where")
    web.find(marker="import-url").type(ABS)
    web.find(marker="wizard-next").click()
    await web.should_see("Step 3 of 7: Sign-in")
    await web.should_see("Needs the API token.")
    web.find(marker="wizard-next").click()
    await notified(web, "Still needed: API token")
    web.find(marker="cred-token").type(TOKEN)
    web.find(marker="wizard-next").click()
    await web.should_see("Step 4 of 7: Library")
    web.find(marker="wizard-next").click()
    await web.should_see("Step 5 of 7: Test")
    web.find(marker="wizard-next").click()
    await notified(web, "Test the connection first")
    web.find(marker="save-test").click()
    await web.should_see("Connected.", retries=100)


# -- the wizard --------------------------------------------------------------------------------


async def test_wizard_previews_maps_users_and_imports(
    web: User, admin: EchoBookApi, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    repo = await repo_for(admin)
    reader = await admin.create_user("reader", "reader password 123", display_name="Reader")
    await admin.add_share(repo.id, username="reader")  # only readers of the repo can be matched
    await sign_in(web)
    await web.open("/import")
    await web.should_see("Imported books go through Review")
    await web.should_see("No connections yet")
    assert element(web, "import-help").props["href"] == pages.GUIDE_URL
    with fake_abs(admin=True) as source:
        await walk_to_test(web)
        await web.should_see("signed in as reader")
        # The token went to the source, and is gone from the form and the page.
        assert source.calls and any(
            call.request.headers.get("Authorization") == f"Bearer {TOKEN}" for call in source.calls
        )
        no_secret_anywhere(web, TOKEN)
        (connection,) = await ImportsApi(admin).connections()
        assert connection.credentials == ["token"]
        assert connection.repo_id == repo.id  # the only library, chosen already

        web.find(marker="wizard-next").click()
        await web.should_see("Step 6 of 7: Preview")
        await web.should_see("The Lantern Keeper", retries=100)
        await web.should_see("New: 1")
        await web.should_see("No files: 1")
        await web.should_see("Audiobooks (books and audiobooks)")
        # The source's "reader" is suggested as EchoBook's reader; "guest" has no match.
        await web.should_see("suggested: Reader (same name or email)")
        assert element(web, "map-u-reader").value == str(reader.id)
        assert element(web, "map-u-guest").value == ""
        element(web, "library-lib-pods").value = False
        web.find(marker="refresh-preview").click()
        for _ in range(100):
            saved = await ImportsApi(admin).connection(connection.id)
            if saved.config.library_ids == ["lib-books"]:
                break
            await asyncio.sleep(0.05)
        assert saved.config.library_ids == ["lib-books"], web.notify.messages
        assert saved.user_map == {"u-reader": reader.id}

        web.find(marker="wizard-next").click()
        await web.should_see("Step 7 of 7: Start")
        await web.should_see("Follow the library's rule")
        await web.should_see("Import reading and listening progress")
        element(web, "review-mode").value = "review"
        web.find(marker="start-import").click()
        await notified(web, "Import started")
        await web.should_see("Records", retries=100)
        await web.should_see("Every imported book waits in Review.", retries=100)

        started = await ImportsApi(admin).connection(connection.id)
        assert started.config.auto_approve is False and started.config.import_progress
        assert started.last_job_id is not None
        for _ in range(400):
            job = await admin.job(started.last_job_id)
            if job.finished:
                break
            await asyncio.sleep(0.05)
        assert job.status == "done", job.message
        # The card follows the job live, and shows the sync once it is done.
        await web.should_see("Last synced", retries=200)

        records = await ImportsApi(admin).records(connection.id)
        assert records.total >= 1
    for record in caplog.records:
        assert TOKEN not in record.getMessage()
    no_secret_anywhere(web, TOKEN)


async def test_records_tab_filters_and_links(web: User, admin: EchoBookApi) -> None:
    repo = await repo_for(admin)
    imports = ImportsApi(admin)
    connection = await imports.create(
        "Home ABS", "audiobookshelf", repo.id, {"url": ABS}, {"token": SecretStr(TOKEN)}
    )
    with fake_abs():
        started = await imports.sync(connection.id)
        for _ in range(400):
            job = await admin.job(started.job.id)
            if job.finished:
                break
            await asyncio.sleep(0.05)
        for _ in range(400):
            page = await imports.records(connection.id)
            if page.items and all(r.status != "queued" for r in page.items):
                break
            await asyncio.sleep(0.1)
    (record,) = page.items
    await sign_in(web)
    await web.open(f"/import/{connection.id}?tab=records")
    await web.should_see("The Lantern Keeper", retries=100)
    await web.should_see("Showing 1 of 1.")
    if record.item_id:
        await web.should_see("Review item")
    if record.book_id:
        await web.should_see("Open the book")
    web.find(marker="filter-failed").click()
    await web.should_see("No books with this status.", retries=50)
    web.find(marker="filter-all").click()
    await web.should_see("Showing 1 of 1.", retries=50)


async def test_a_source_that_is_down_is_a_clear_error(web: User, admin: EchoBookApi) -> None:
    repo = await repo_for(admin)
    connection = await ImportsApi(admin).create(
        "Down", "audiobookshelf", repo.id, {"url": ABS}, {"token": SecretStr(TOKEN)}
    )
    await sign_in(web)
    with fake_abs() as _:
        await web.open(f"/import/{connection.id}/edit")
        await web.should_see("Step 2 of 7: Where")
        web.find(marker="wizard-next").click()
        await web.should_see("API token saved")
        for _ in range(2):
            web.find(marker="wizard-next").click()
        await web.should_see("Step 5 of 7: Test")
        web.find(marker="save-test").click()
        await web.should_see("Connected.", retries=100)
    with fake_abs(down=True):
        web.find(marker="wizard-next").click()
        await web.should_see("The source couldn't be reached", retries=200)
        await web.should_see("Change the address or sign-in")
    with fake_abs(down=True):
        web.find(marker="wizard-back").click()
        await web.should_see("Step 5 of 7: Test")
        web.find(marker="save-test").click()
        await web.should_see("It didn't work", retries=200)


async def test_changing_the_address_asks_for_the_credentials_again(
    web: User, admin: EchoBookApi
) -> None:
    repo = await repo_for(admin)
    imports = ImportsApi(admin)
    connection = await imports.create(
        "Home ABS", "audiobookshelf", repo.id, {"url": ABS}, {"token": SecretStr(TOKEN)}
    )
    await sign_in(web)
    await web.open(f"/import/{connection.id}/edit")
    await web.should_see("Step 2 of 7: Where")
    await web.should_not_see("You changed the address")
    url = element(web, "import-url")
    url.value = "http://abs2.example"
    await web.should_see("You changed the address")
    web.find(marker="wizard-next").click()
    await web.should_see("API token: enter again")
    web.find(marker="wizard-next").click()
    await notified(web, "Still needed: API token")
    web.find(marker="cred-token").type(NEW_TOKEN)
    web.find(marker="wizard-next").click()
    await web.should_see("Step 4 of 7: Library")
    web.find(marker="wizard-next").click()
    await web.should_see("Step 5 of 7: Test")
    with fake_abs():
        web.find(marker="save-test").click()
        await web.should_see(marker="test-result", retries=100)  # abs2 isn't there: it fails
        for _ in range(100):
            saved = await imports.connection(connection.id)
            if saved.config.url == "http://abs2.example":
                break
            await asyncio.sleep(0.05)
    assert saved.config.url == "http://abs2.example" and saved.credentials == ["token"]
    no_secret_anywhere(web, TOKEN, NEW_TOKEN)


async def test_folder_imports_are_for_administrators(
    web: User, admin: EchoBookApi, server: Server
) -> None:
    await admin.create_user("bob", "bob password 123", display_name="Bob")
    await sign_in(web)
    await web.open("/import/new")
    await web.should_see("Calibre library folder")
    # Every kind the server offers has a card: new kinds need no change here.
    for kind in await ImportsApi(admin).kinds():
        await web.should_see(marker=f"kind-{kind.kind}")
    web.find(marker="kind-calibre-library").click()
    await web.should_see("Folder on the EchoBook server")
    await web.should_see("ECHOBOOK_IMPORT_ROOTS")
    web.find(marker="account").click()
    web.find(marker="sign-out").click()
    await web.should_see("Sign in", retries=50)
    await sign_in(web, "bob", "bob password 123")
    await web.open("/import/new")
    await web.should_see("Audiobookshelf")
    await web.should_see("is for administrators")
    await web.should_not_see(marker="kind-calibre-library")
    # Bob manages no library: the library step says so.
    web.find(marker="kind-audiobookshelf").click()
    await web.should_see("Step 2 of 7: Where")
    web.find(marker="import-url").type(ABS)
    web.find(marker="wizard-next").click()
    await web.should_see("Step 3 of 7: Sign-in")
    web.find(marker="cred-token").type(TOKEN)
    web.find(marker="wizard-next").click()
    await web.should_see("You don't manage any library yet.")


async def paused_import(server: Server, owner: uuid.UUID, connection: uuid.UUID) -> uuid.UUID:
    """An import job for the connection that stays unfinished (paused before any worker could
    take it), as if an import were running."""
    engine = make_engine(server.settings.resolved_database_url())
    try:
        async with make_sessionmaker(engine)() as session:
            job = await job_service.enqueue(
                session, "import.sync", owner, {"connection_id": str(connection)}
            )
            job.status = "paused"
            await session.commit()
            return job.id
    finally:
        await engine.dispose()


async def test_sync_and_delete_say_when_an_import_is_running(
    web: User, admin: EchoBookApi, server: Server
) -> None:
    repo = await repo_for(admin)
    me = await admin.me()
    connection = await ImportsApi(admin).create(
        "Busy", "audiobookshelf", repo.id, {"url": ABS}, {"token": SecretStr(TOKEN)}
    )
    await paused_import(server, me.id, connection.id)
    await sign_in(web)
    await web.open("/import")
    await web.should_see("Busy")
    await web.should_see("Never synced")
    web.find(marker=f"sync-{connection.id}").click()
    await notified(web, "already running")
    web.find(marker=f"delete-{connection.id}").click()
    await web.should_see("The books it imported stay in the library.")
    web.find(kind=ui.button, content="Delete").click()
    await notified(web, "importing right now")
    assert [c.id for c in await ImportsApi(admin).connections()] == [connection.id]


async def test_sync_now_full_resync_and_delete(web: User, admin: EchoBookApi) -> None:
    repo = await repo_for(admin)
    connection = await ImportsApi(admin).create(
        "Shelf", "audiobookshelf", repo.id, {"url": ABS}, {"token": SecretStr(TOKEN)}
    )
    await sign_in(web)
    await web.open("/import")
    await web.should_see("Shelf")
    await web.should_see("API token saved")
    with fake_abs():
        web.find(marker=f"full-sync-{connection.id}").click()
        await web.should_see("Look at every book in Shelf again")
        web.find(kind=ui.button, content="Re-sync everything").click()
        await notified(web, "Shelf: import queued")
        await web.should_see("Job details", retries=50)
        await web.should_see("Last synced", retries=400)
    web.find(marker=f"delete-{connection.id}").click()
    await web.should_see("The books it imported stay in the library.")
    web.find(kind=ui.button, content="Delete").click()
    await notified(web, "Deleted Shelf")
    await web.should_see("No connections yet", retries=50)
    assert await ImportsApi(admin).connections() == []


async def test_import_is_in_the_rail(web: User, admin: EchoBookApi) -> None:
    await sign_in(web)
    await web.open("/import")
    rail = element(web, "rail-import")
    assert rail.props.get("aria-current") == "page"
    await web.should_see("New import")
