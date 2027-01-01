"""The API client against a real echobook-server (see conftest.py)."""

import asyncio
from pathlib import Path

import pyotp
import pytest

from echobook_web.api import (
    ApiError,
    EchoBookApi,
    MemoryTokenStore,
    SignInRequired,
    StoredTokens,
)

from .conftest import ADMIN, ADMIN_PASSWORD


async def _user(admin: EchoBookApi, server_url: str, name: str) -> EchoBookApi:
    await admin.create_user(name, f"{name} password 123", display_name=name.title())
    api = EchoBookApi(server_url, device_name="pytest")
    await api.login(name, f"{name} password 123")
    return api


def _expire_access_token(api: EchoBookApi) -> None:
    """Make the stored access token unusable, as if 15 minutes had passed."""
    tokens = api.tokens.get()
    assert tokens is not None
    api.tokens.set(StoredTokens("not-a-token", tokens.refresh_token, tokens.expires_at))


async def test_setup_then_login(anon: EchoBookApi) -> None:
    info = await anon.server_info()
    assert info.compatible
    assert await anon.needs_setup()
    user = await anon.setup(ADMIN, ADMIN_PASSWORD, email="admin@example.com", display_name="Ada")
    assert user.is_admin and user.display_name == "Ada"
    assert not await anon.needs_setup()
    with pytest.raises(ApiError) as exc:
        await anon.setup("other", ADMIN_PASSWORD)
    assert exc.value.status in (403, 409)

    with pytest.raises(SignInRequired):
        await anon.me()
    with pytest.raises(ApiError) as wrong:
        await anon.login(ADMIN, "wrong password")
    assert wrong.value.status == 401 and wrong.value.detail
    result = await anon.login(ADMIN, ADMIN_PASSWORD)
    assert not result.mfa_required and anon.signed_in
    assert (await anon.me()).username == ADMIN


async def test_refresh_on_401_and_rotation(admin: EchoBookApi, server_url: str) -> None:
    before = admin.tokens.get()
    assert before is not None
    _expire_access_token(admin)
    assert (await admin.me()).username == ADMIN
    after = admin.tokens.get()
    assert after is not None and after.refresh_token != before.refresh_token

    # The old refresh token worked once: using it again fails (and the server revokes the family).
    stale = EchoBookApi(server_url)
    stale.tokens.set(StoredTokens("not-a-token", before.refresh_token, 0))
    with pytest.raises(SignInRequired):
        await stale.me()
    assert not stale.signed_in
    await stale.aclose()


async def test_concurrent_requests_refresh_once(admin: EchoBookApi) -> None:
    """Rotating refresh tokens work once, and reuse revokes the session: if two requests both
    refreshed with the same token, the second would sign the user out."""
    _expire_access_token(admin)
    results = await asyncio.gather(*(admin.me() for _ in range(8)))
    assert {user.username for user in results} == {ADMIN}
    assert (await admin.sessions())[0].device_name == "pytest"


async def test_refresh_is_serialised_per_session_across_clients(
    admin: EchoBookApi, server_url: str
) -> None:
    """Two API clients sharing one token store (two browser tabs) refresh only once."""
    tokens = admin.tokens.get()
    assert tokens is not None
    shared = MemoryTokenStore()
    shared.set(StoredTokens("not-a-token", tokens.refresh_token, tokens.expires_at))
    tabs = [EchoBookApi(server_url, tokens=shared) for _ in range(2)]
    users = await asyncio.gather(*(tab.me() for tab in tabs for _ in range(3)))
    assert len(users) == 6
    for tab in tabs:
        await tab.aclose()


async def test_logout_ends_session(admin: EchoBookApi, server_url: str) -> None:
    tokens = admin.tokens.get()
    assert tokens is not None
    await admin.logout()
    assert not admin.signed_in
    again = EchoBookApi(server_url)
    again.tokens.set(StoredTokens("not-a-token", tokens.refresh_token, 0))
    with pytest.raises(SignInRequired):
        await again.me()
    await again.aclose()


async def test_mfa(admin: EchoBookApi, server_url: str) -> None:
    setup = await admin.start_totp()
    assert setup.otpauth_uri.startswith("otpauth://")
    totp = pyotp.TOTP(setup.secret)
    with pytest.raises(ApiError):
        await admin.confirm_totp("000000" if totp.now() != "000000" else "111111")
    codes = await admin.confirm_totp(totp.now())
    assert len(codes) >= 5 and (await admin.me()).mfa_enabled

    async with EchoBookApi(server_url, device_name="second") as second:
        result = await second.login(ADMIN, ADMIN_PASSWORD)
        assert result.mfa_required and result.mfa_token and result.tokens is None
        assert not second.signed_in
        with pytest.raises(ApiError) as bad:
            await second.login_mfa(result.mfa_token, "not a code")
        assert bad.value.status == 401
        await second.login_mfa(result.mfa_token, codes[0])  # a recovery code
        assert (await second.me()).username == ADMIN
        devices = {s.device_name for s in await second.sessions()}
        assert devices == {"pytest", "second"}

    # A wrong password is a 401 that must not sign the user out or be retried.
    with pytest.raises(ApiError) as wrong:
        await admin.disable_totp("wrong password", totp.now())
    assert wrong.value.status == 401 and not isinstance(wrong.value, SignInRequired)
    assert admin.signed_in

    new_codes = await admin.regenerate_recovery_codes(codes[1])
    assert set(new_codes).isdisjoint(codes)
    await admin.disable_totp(ADMIN_PASSWORD, new_codes[0])
    assert not (await admin.me()).mfa_enabled


async def test_profile_password_and_sessions(admin: EchoBookApi, server_url: str) -> None:
    me = await admin.update_me(display_name="Grace", email="grace@example.com")
    assert me.display_name == "Grace" and me.email == "grace@example.com"

    other = EchoBookApi(server_url, device_name="other")
    await other.login(ADMIN, ADMIN_PASSWORD)
    sessions = await admin.sessions()
    assert len(sessions) == 2
    target = next(s for s in sessions if s.device_name == "other")
    await admin.revoke_session(target.id)
    _expire_access_token(other)
    with pytest.raises(SignInRequired):
        await other.me()

    await other.login(ADMIN, ADMIN_PASSWORD)
    with pytest.raises(ApiError) as wrong:
        await admin.change_password("wrong", "a brand new password")
    assert wrong.value.status == 401 and admin.signed_in
    await admin.change_password(ADMIN_PASSWORD, "a brand new password")
    assert (await admin.me()).username == ADMIN  # this device got new tokens
    _expire_access_token(other)
    with pytest.raises(SignInRequired):  # the other device was signed out
        await other.me()
    await other.aclose()


async def test_users(admin: EchoBookApi, server_url: str) -> None:
    bob = await admin.create_user("bob", "bob password 123", email="bob@example.com")
    assert not bob.is_admin
    with pytest.raises(ApiError) as dup:
        await admin.create_user("bob", "another password 123")
    assert dup.value.status == 409
    assert {u.username for u in await admin.users()} == {ADMIN, "bob"}
    bob = await admin.update_user(bob.id, display_name="Bob", is_admin=True)
    assert bob.is_admin and (await admin.user(bob.id)).display_name == "Bob"

    async with EchoBookApi(server_url) as bob_api:
        await bob_api.login("bob", "bob password 123")
        await admin.update_user(bob.id, is_admin=False)
        with pytest.raises(ApiError) as forbidden:
            await bob_api.users()
        assert forbidden.value.status == 403
        await admin.update_user(bob.id, is_active=False)
        with pytest.raises(SignInRequired):
            await bob_api.me()

    me = await admin.me()
    with pytest.raises(ApiError):  # the last administrator can't be demoted
        await admin.update_user(me.id, is_admin=False)
    await admin.delete_user(bob.id)
    assert [u.username for u in await admin.users()] == [ADMIN]


async def test_orgs_members_and_groups(admin: EchoBookApi, server_url: str) -> None:
    carol = await _user(admin, server_url, "carol")
    org = await admin.create_org("Book Club", "book-club")
    assert org.my_role == "owner"
    org = await admin.update_org(org.id, name="The Book Club", require_mfa=False)
    assert org.name == "The Book Club"
    member = await admin.add_member(org.id, "carol")
    assert member.role == "member"
    with pytest.raises(ApiError) as missing:
        await admin.add_member(org.id, "nobody")
    assert missing.value.status in (404, 422)
    assert (await admin.set_role(org.id, member.user_id, "admin")).role == "admin"
    assert {m.username for m in await carol.members(org.id)} == {ADMIN, "carol"}
    with pytest.raises(ApiError) as owners_only:
        await carol.update_org(org.id, require_mfa=True)
    assert owners_only.value.status == 403

    group = await carol.create_group(org.id, "Readers")
    group = await carol.rename_group(org.id, group.id, "Avid readers")
    await carol.add_group_member(org.id, group.id, member.user_id)
    assert [m.username for m in await carol.group_members(org.id, group.id)] == ["carol"]
    assert (await carol.groups(org.id))[0].member_count == 1
    await carol.remove_group_member(org.id, group.id, member.user_id)
    await carol.delete_group(org.id, group.id)
    assert await carol.groups(org.id) == []

    await admin.remove_member(org.id, member.user_id)
    assert await carol.orgs() == []
    await admin.delete_org(org.id)
    assert await admin.orgs() == []
    await carol.aclose()


async def test_storage_and_grants(admin: EchoBookApi, server_url: str, tmp_path: Path) -> None:
    dave = await _user(admin, server_url, "dave")
    default = await admin.storage()
    assert [s.name for s in default] == ["Server library"]

    with pytest.raises(ApiError) as bad:
        await admin.create_storage("Nowhere", "")
    assert bad.value.status == 422
    root = tmp_path / "shelf"
    root.mkdir()
    shelf = await admin.create_storage("Shelf", str(root), quota_bytes=10_000)
    assert shelf.healthy and shelf.config == {"root": str(root)}
    shelf = await admin.update_storage(shelf.id, name="Big shelf", clear_quota=True)
    assert shelf.name == "Big shelf" and shelf.quota_bytes is None
    assert (await admin.check_storage(shelf.id)).healthy

    assert await dave.storage() == []
    with pytest.raises(ApiError) as forbidden:
        await dave.create_storage("Mine", str(root))
    assert forbidden.value.status == 403
    dave_id = (await dave.me()).id
    grant = await admin.add_grant(shelf.id, user_id=dave_id, quota_bytes=5_000)
    assert grant.user_id == dave_id and grant.quota_bytes == 5_000
    grant = await admin.update_grant(shelf.id, grant.id, clear_quota=True)
    assert grant.quota_bytes is None
    seen = await dave.storage()
    assert [s.name for s in seen] == ["Big shelf"] and seen[0].config is None
    assert [g.id for g in await admin.grants(shelf.id)] == [grant.id]
    await admin.remove_grant(shelf.id, grant.id)
    assert await dave.storage() == []
    await admin.delete_storage(shelf.id)
    assert (await admin.storage_location(default[0].id)).name == "Server library"
    await dave.aclose()


async def test_repos_and_shares(admin: EchoBookApi, server_url: str) -> None:
    erin = await _user(admin, server_url, "erin")
    location = (await admin.storage())[0]
    repo = await admin.create_repo("My Books", location.id, description="Mine")
    assert repo.my_permission == "manage" and not repo.dlna_active
    repo = await admin.update_repo(
        repo.id, name="Our Books", dlna_enabled=True, path_template="{author}/{title}"
    )
    assert repo.dlna_enabled and repo.name == "Our Books"
    with pytest.raises(ApiError) as bad_template:
        await admin.update_repo(repo.id, path_template="../escape")
    assert bad_template.value.status == 422

    share = await admin.add_share(repo.id, username="erin", permission="read")
    assert share.label == "erin"
    assert [r.my_permission for r in await erin.repos()] == ["read"]
    with pytest.raises(ApiError) as cannot_manage:
        await erin.update_repo(repo.id, name="Mine now")
    assert cannot_manage.value.status == 403
    share = await admin.update_share(repo.id, share.id, "write")
    assert (await erin.repo(repo.id)).my_permission == "write"
    assert [s.permission for s in await admin.shares(repo.id)] == ["write"]
    await admin.remove_share(repo.id, share.id)
    assert await erin.repos() == []

    org = await admin.create_org("Family", "family")
    group = await admin.create_group(org.id, "Kids")
    with pytest.raises(ApiError) as no_space:
        await admin.create_repo("Family books", location.id, org_id=org.id)
    assert no_space.value.status == 403
    await admin.add_grant(location.id, org_id=org.id)
    org_repo = await admin.create_repo("Family books", location.id, org_id=org.id)
    assert org_repo.owner_org_id == org.id
    group_share = await admin.add_share(org_repo.id, group_id=group.id)
    assert group_share.label == "Kids"
    await admin.delete_repo(org_repo.id)
    await admin.delete_repo(repo.id)
    assert await admin.repos() == []
    await erin.aclose()
