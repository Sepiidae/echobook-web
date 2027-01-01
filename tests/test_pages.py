"""NiceGUI pages in a simulated browser, against a real server (see conftest.py)."""

import asyncio
from pathlib import Path

import pyotp
from nicegui import ui
from nicegui.testing.user import User

from echobook_web.api import EchoBookApi

from .conftest import ADMIN, ADMIN_PASSWORD


async def notified(web: User, text: str) -> None:
    """Wait for a notification containing `text`."""
    for _ in range(100):
        if any(text in message for message in web.notify.messages):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"no notification with {text!r}: {web.notify.messages}")


async def sign_in(
    web: User,
    username: str = ADMIN,
    password: str = ADMIN_PASSWORD,
    expect: str | None = "Welcome, ",
) -> None:
    await web.open("/login")
    web.find("Username or email").type(username)
    web.find("Password").type(password)
    web.find(kind=ui.button, content="Sign in").click()
    if expect:
        await web.should_see(expect, retries=50)


async def test_first_run_setup_signs_in(web: User, anon: EchoBookApi) -> None:
    await web.open("/")
    await web.should_see("Set up EchoBook")
    web.find("Username").type(ADMIN)
    web.find("Password").type(ADMIN_PASSWORD)
    web.find("Repeat the password").type(ADMIN_PASSWORD)
    web.find("Create administrator").click()
    await web.should_see("Welcome, admin", retries=50)
    assert not await anon.needs_setup()


async def test_signed_out_pages_go_to_sign_in(web: User, admin: EchoBookApi) -> None:
    await web.open("/repos")
    await web.should_see("Sign in")
    await web.should_not_see("Repositories")


async def test_sign_in_shows_server_errors(web: User, admin: EchoBookApi) -> None:
    await sign_in(web, password="wrong password", expect=None)
    for _ in range(50):
        if web.notify.messages:
            break
        await asyncio.sleep(0.05)
    await web.should_see("Username or email")
    assert any("isn't right" in m or "wrong" in m.lower() for m in web.notify.messages), (
        web.notify.messages
    )


async def test_sign_in_with_two_factor_and_sign_out(web: User, admin: EchoBookApi) -> None:
    setup = await admin.start_totp()
    totp = pyotp.TOTP(setup.secret)
    codes = await admin.confirm_totp(totp.now())

    await sign_in(web, expect=None)
    await web.should_see("Enter the code from your authenticator app", retries=50)
    web.find("Code").type(codes[0])  # the TOTP code was just used: a recovery code
    web.find("Verify").click()
    await web.should_see("Welcome, Admin", retries=50)
    devices = {s.device_name for s in await admin.sessions()}
    assert len(devices) == 2

    web.find(marker="sign-out").click()
    await web.should_see("Username or email", retries=50)
    await web.open("/account")
    await web.should_see("Username or email")


async def test_non_admin_sees_no_admin_pages(
    web: User, admin: EchoBookApi, server_url: str
) -> None:
    await admin.create_user("reader", "reader password 123")
    await sign_in(web, "reader", "reader password 123")
    await web.should_see("Welcome, reader")
    await web.should_see("Repositories")
    await web.should_not_see("Storage locations")
    await web.should_not_see("New organization")
    await web.open("/admin/users")
    await web.should_see("Only administrators can manage users.")
    await web.open("/admin/storage")
    await web.should_see("Only administrators can manage storage locations.")


async def test_account_turns_on_two_factor(web: User, admin: EchoBookApi) -> None:
    await sign_in(web)
    await web.open("/account")
    await web.should_see("Off: signing in needs only your password.")
    await web.should_see("pytest")  # the admin fixture's session is listed
    web.find("Turn on").click()
    await web.should_see("Scan this code with an authenticator app", retries=20)
    label = next(iter(web.find(marker="totp-secret").elements))
    secret = label.text  # type: ignore[attr-defined]
    web.find("Code").type(pyotp.TOTP(secret).now())
    web.find(marker="confirm-totp").click()
    await web.should_see("I've saved them", retries=50)
    await web.should_see("On: signing in needs a code from your authenticator app.")
    assert (await admin.me()).mfa_enabled


async def test_admin_adds_user(web: User, admin: EchoBookApi) -> None:
    await sign_in(web)
    await web.open("/admin/users")
    await web.should_see("Admin (admin)")
    web.find("Add user").click()
    web.find("Username").type("newbie")
    web.find("Password").type("newbie password 123")
    web.find(marker="submit").click()
    await web.should_see("newbie (newbie)", retries=50)
    assert "newbie" in {u.username for u in await admin.users()}


async def test_admin_storage_page(web: User, admin: EchoBookApi, tmp_path: Path) -> None:
    await sign_in(web)
    await web.open("/admin/storage")
    await web.should_see("Server library")
    await web.should_see("Working")
    web.find("Add location").click()
    web.find("Name").type("Shelf")
    web.find("Folder on the server").type(str(tmp_path / "missing" / "\0bad"))
    web.find(marker="submit").click()
    await notified(web, "")  # refused with the server's message; the dialog stays
    await web.should_see("Add a storage location")


async def test_orgs_and_repos_pages(web: User, admin: EchoBookApi) -> None:
    org = await admin.create_org("Book Club", "book-club")
    await admin.create_user("fay", "fay password 123")
    await sign_in(web)
    await web.open("/orgs")
    await web.should_see("Book Club")
    await web.open(f"/orgs/{org.id}")
    await web.should_see("Members must use two-factor sign-in")
    web.find("Username").type("fay")
    web.find(marker="add-member").click()
    await notified(web, "fay added")
    assert {m.username for m in await admin.members(org.id)} == {ADMIN, "fay"}

    location = (await admin.storage())[0]
    repo = await admin.create_repo("Shelf", location.id)
    await web.open("/repos")
    await web.should_see("Shelf")
    await web.open(f"/repos/{repo.id}")
    await web.should_see("Not shared with anyone.")
    web.find("Username").type("fay")
    web.find(marker="add-share").click()
    await notified(web, "Shared with fay")
    assert [s.label for s in await admin.shares(repo.id)] == ["fay"]
