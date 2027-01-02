"""Reading apps (OPDS): app passwords on the account page and the admin switch, against the real
server. The new password must be shown once and then be gone: not in the page, not in a reload,
not in NiceGUI storage."""

import json
import logging

import httpx
import pytest
from nicegui import app, ui
from nicegui.testing.user import User
from starlette.requests import Request

from echobook_web.api import ApiError, EchoBookApi
from echobook_web.pages.opds import feed_urls, public_origin

from .test_library import BOB_PASSWORD, bob
from .test_pages import notified, sign_in

__all__ = ["bob"]  # a fixture


def request(headers: dict[str, str], scheme: str = "http", server: str = "web:8081") -> Request:
    host, port = server.split(":")
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    if not any(k == b"host" for k, _ in raw):
        raw.append((b"host", server.encode()))
    scope = {
        "type": "http",
        "scheme": scheme,
        "server": (host, int(port)),
        "path": "/account",
        "headers": raw,
    }
    return Request(scope)


def test_feed_addresses_use_the_origin_the_browser_sees() -> None:
    assert public_origin(request({})) == "http://web:8081"
    behind = request({"Host": "books.example", "X-Forwarded-Proto": "https"})
    assert public_origin(behind) == "https://books.example"
    forwarded = request({"X-Forwarded-Host": "a.example, b", "X-Forwarded-Proto": "https, http"})
    assert public_origin(forwarded) == "https://a.example"
    assert public_origin(None) == ""

    class Opds:
        feed_path = "/opds"
        feed_v2_path = "/opds/v2"

    urls = feed_urls("https://books.example/", Opds())  # type: ignore[arg-type]
    assert urls == {"v1": "https://books.example/opds", "v2": "https://books.example/opds/v2"}


async def test_app_passwords_through_the_api(admin: EchoBookApi, server_url: str) -> None:
    assert not (await admin.opds_settings()).enabled
    assert (await admin.update_opds_settings(True)).enabled
    created = await admin.create_app_password("KOReader")
    secret = created.password.get_secret_value()
    assert secret not in repr(created) and secret not in str(created)  # never in a log line
    assert [p.name for p in await admin.app_passwords()] == ["KOReader"]
    async with httpx.AsyncClient(base_url=server_url) as http:
        feed = await http.get("/opds", auth=(created.username, secret))
        assert feed.status_code == 200
        await admin.revoke_app_password(created.id)
        assert (await http.get("/opds", auth=(created.username, secret))).status_code == 401
    assert await admin.app_passwords() == []


async def test_the_51st_app_password_is_refused(admin: EchoBookApi) -> None:
    for n in range(50):
        await admin.create_app_password(f"app {n}")
    with pytest.raises(ApiError) as refused:
        await admin.create_app_password("one too many")
    assert refused.value.status == 409


async def test_admin_turns_opds_on_and_off(web: User, admin: EchoBookApi) -> None:
    await sign_in(web)
    await web.open("/admin/opds")
    await web.should_see(marker="opds-enabled")
    await web.should_see("The catalog is off.")
    web.find(marker="opds-enabled").click()
    await notified(web, "OPDS is on")
    assert (await admin.opds_settings()).enabled
    await web.open("/admin/opds")
    await web.should_see("The catalog is on.")


async def test_non_admin_can_not_switch_opds(
    web: User, admin: EchoBookApi, bob: EchoBookApi
) -> None:
    await sign_in(web, "bob", BOB_PASSWORD, expect="Welcome, Bob")
    await web.open("/admin/opds")
    await web.should_see("Only administrators can turn OPDS on or off.")
    await web.open("/account")
    await web.should_see(marker="reading-apps")
    await web.should_see("OPDS is off on this server: ask an administrator to turn it on.")


async def test_account_creates_shows_once_and_revokes_an_app_password(
    web: User, admin: EchoBookApi, server_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await admin.update_opds_settings(True)
    await sign_in(web)
    await web.open("/account")
    await web.should_see(marker="reading-apps")
    await web.should_not_see(marker="opds-off")
    await web.should_see("No app passwords yet.")
    for key, path in (("v1", "/opds"), ("v2", "/opds/v2")):
        label = next(iter(web.find(marker=f"feed-{key}").elements))
        assert label.text.startswith("http") and label.text.endswith(path)  # type: ignore[attr-defined]
    await web.should_see("KOReader (Kobo, Kindle, PocketBook, Android)")

    web.find(marker="create-app-password").click()
    await notified(web, "Name the app password first")
    web.find(marker="app-name").type("Thorium on my laptop")
    web.find(marker="create-app-password").click()
    await web.should_see(marker="new-password", retries=20)
    await web.should_see("it won't be shown again", retries=5)
    value = next(iter(web.find(marker="new-password-value").elements))
    secret: str = value.text  # type: ignore[attr-defined]
    username = next(iter(web.find(marker="new-username").elements))
    assert username.text == "admin"  # type: ignore[attr-defined]
    async with httpx.AsyncClient(base_url=server_url) as http:
        assert (await http.get("/opds/v2", auth=("admin", secret))).status_code == 200

    web.find(marker="done").click()
    await web.should_not_see(marker="new-password")
    await web.should_see("Thorium on my laptop")
    await web.should_not_see(secret)

    # Not kept anywhere: storage, logs, or the page after a reload.
    stored = json.dumps(
        [dict(app.storage.general), *(dict(s) for s in app.storage._users.values())],
        default=str,
    )
    assert secret not in stored
    assert secret not in caplog.text
    await web.open("/account")
    await web.should_see("Thorium on my laptop")
    await web.should_not_see(secret)
    await web.should_not_see(marker="new-password")

    (item,) = await admin.app_passwords()
    web.find(marker=f"revoke-{item.id}").click()
    await web.should_see("Revoke “Thorium on my laptop”?", retries=20)
    web.find(kind=ui.button, content="Revoke").click()
    await notified(web, "Revoked")
    await web.should_see("No app passwords yet.")
    async with httpx.AsyncClient(base_url=server_url) as http:
        assert (await http.get("/opds/v2", auth=("admin", secret))).status_code == 401
