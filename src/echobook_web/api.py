"""Client for the EchoBook REST API (`/api/v1`).

Typed with pydantic models that mirror the server's OpenAPI document
(`echobook-server/openapi/v1.json`). Access tokens last 15 minutes: the client refreshes them
before they run out and, if the server still answers 401, refreshes once and retries. Refresh
tokens rotate (each works once), so refreshes for one session are serialised by the token store's
lock. When the session can't be refreshed, `SignInRequired` is raised.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
import weakref
from collections.abc import AsyncGenerator, AsyncIterator, MutableMapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, TypeVar
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, TypeAdapter

from . import __version__

SUPPORTED_API = 1
PREFIX = "/api/v1"
# Refresh this long before the access token expires, so a request doesn't race the expiry.
EXPIRY_MARGIN = 30.0
# Event streams send a keepalive every 15 seconds: give up on one that has been silent far longer.
STREAM_TIMEOUT = httpx.Timeout(15.0, read=60.0)

Role = Literal["owner", "admin", "member"]
Permission = Literal["read", "write", "manage"]

M = TypeVar("M", bound=BaseModel)


# -- errors ------------------------------------------------------------------------------------


class ApiError(Exception):
    """The server refused a request. `detail` is written to be shown to the user."""

    def __init__(self, status: int, detail: str, retry_after: int | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.retry_after = retry_after

    @property
    def message(self) -> str:
        text = self.detail[:1].upper() + self.detail[1:]
        if self.retry_after:
            text += f". Try again in {_duration(self.retry_after)}."
        return text

    @classmethod
    def from_response(cls, response: httpx.Response) -> ApiError:
        detail = _detail(response)
        retry_after = None
        if response.status_code == 429:
            try:
                retry_after = int(response.headers.get("Retry-After", ""))
            except ValueError:
                retry_after = None
        return cls(response.status_code, detail, retry_after)


class SignInRequired(ApiError):
    """There is no session, or it has ended: the user has to sign in again."""


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.reason_phrase or f"the server answered {response.status_code}"
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):  # request validation: [{"loc": [...], "msg": "..."}]
        parts = []
        for item in detail:
            if isinstance(item, dict):
                field = ".".join(str(p) for p in item.get("loc", [])[1:]) or "request"
                parts.append(f"{field}: {item.get('msg', 'invalid')}")
        if parts:
            return "; ".join(parts)
    return response.reason_phrase or f"the server answered {response.status_code}"


def _duration(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds} seconds"
    return f"{round(seconds / 60)} minutes"


# -- models ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ServerInfo:
    version: str
    api_min: int
    api_max: int
    min_web: str

    @property
    def compatible(self) -> bool:
        version_ok = _parse(__version__) >= _parse(self.min_web)
        return self.api_min <= SUPPORTED_API <= self.api_max and version_ok


def _parse(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("+")[0].split("-")[0].split("."))


class Tokens(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class LoginResult(BaseModel):
    mfa_required: bool = False
    mfa_token: str | None = None
    tokens: Tokens | None = None


class User(BaseModel):
    id: uuid.UUID
    username: str
    email: str | None
    display_name: str
    is_admin: bool
    is_active: bool
    mfa_enabled: bool
    created_at: datetime

    @property
    def label(self) -> str:
        return self.display_name or self.username


class TotpSetup(BaseModel):
    secret: str
    otpauth_uri: str


class RecoveryCodes(BaseModel):
    codes: list[str]


class Session(BaseModel):
    id: uuid.UUID
    device_name: str
    last_refreshed_at: datetime
    expires_at: datetime


class Org(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    require_mfa: bool
    my_role: str | None
    created_at: datetime


class Member(BaseModel):
    user_id: uuid.UUID
    username: str
    display_name: str
    role: str


class Group(BaseModel):
    id: uuid.UUID
    name: str
    member_count: int


class GroupMember(BaseModel):
    user_id: uuid.UUID
    username: str
    display_name: str


class Storage(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    config: dict[str, Any] | None
    scope: Literal["server", "user", "org"]
    quota_bytes: int | None
    used_bytes: int
    healthy: bool
    last_checked_at: datetime | None
    last_error: str | None


class Grant(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID | None
    group_id: uuid.UUID | None
    org_id: uuid.UUID | None
    quota_bytes: int | None
    used_bytes: int
    created_at: datetime


JobStatus = Literal[
    "queued", "running", "paused", "waiting_for_user", "done", "failed", "cancelled"
]
FINISHED_JOB: frozenset[JobStatus] = frozenset({"done", "failed", "cancelled"})
# Who may set which priority (server rules): owners may only move their own job back, within
# -100..0 and never above where it is now; administrators may order the whole queue.
OWNER_PRIORITY = (-100, 0)
ADMIN_PRIORITY = (-1000, 1000)


class Job(BaseModel):
    id: uuid.UUID
    kind: str
    owner_user_id: uuid.UUID
    repo_id: uuid.UUID | None
    status: JobStatus
    # What the user asked a running job to do; it happens at the job's next checkpoint.
    requested: Literal["cancel", "pause"] | None
    progress: int
    eta_at: datetime | None
    message: str
    priority: int  # higher runs first, then the oldest
    attempts: int
    max_attempts: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @property
    def finished(self) -> bool:
        return self.status in FINISHED_JOB

    @property
    def can_cancel(self) -> bool:
        if self.status == "running":
            return self.requested != "cancel"
        return self.status in ("queued", "paused", "waiting_for_user")

    @property
    def can_pause(self) -> bool:
        return self.status == "queued" or (self.status == "running" and self.requested is None)

    @property
    def can_resume(self) -> bool:
        return self.status in ("paused", "waiting_for_user") or (
            self.status == "running" and self.requested == "pause"
        )

    @property
    def can_retry(self) -> bool:
        return self.status in ("failed", "cancelled")

    def priority_range(self, is_admin: bool) -> tuple[int, int] | None:
        """The priorities this user may give the job, or None if they can't reorder it."""
        if self.finished:
            return None
        if is_admin:
            return ADMIN_PRIORITY
        low, high = OWNER_PRIORITY
        high = min(high, self.priority)
        return (low, high) if low <= high and not (low == high == self.priority) else None


class JobTask(BaseModel):
    id: uuid.UUID
    key: str
    label: str
    position: int
    status: Literal["pending", "running", "done", "failed"]
    progress: int
    message: str
    started_at: datetime | None
    finished_at: datetime | None


class JobDetail(Job):
    result: dict[str, Any] | None
    tasks: list[JobTask]


@dataclass(frozen=True)
class ServerEvent:
    """One Server-Sent Event. `open` is not sent by the server: the client yields it once the
    stream is connected, so the caller knows when to (re)read whatever the stream doesn't
    replay."""

    event: str
    data: str = ""
    id: str | None = None


async def parse_sse(lines: AsyncIterator[str]) -> AsyncIterator[ServerEvent]:
    """Server-Sent Events from a stream of lines (comments and `retry:` are skipped)."""
    event, data, event_id = "message", list[str](), None
    async for line in lines:
        if line == "":
            if data:
                yield ServerEvent(event, "\n".join(data), event_id)
            event, data = "message", []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
        elif field == "id":
            event_id = value


class Repo(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    description: str
    owner_user_id: uuid.UUID | None
    owner_org_id: uuid.UUID | None
    location_id: uuid.UUID
    path: str
    path_template: str
    dlna_enabled: bool
    dlna_active: bool
    my_permission: Permission
    created_at: datetime


class Share(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID | None
    group_id: uuid.UUID | None
    label: str
    permission: Permission


# -- token storage -----------------------------------------------------------------------------


@dataclass(frozen=True)
class StoredTokens:
    access_token: str
    refresh_token: str
    expires_at: float  # time.time() when the access token runs out

    @classmethod
    def issued(cls, tokens: Tokens) -> StoredTokens:
        return cls(tokens.access_token, tokens.refresh_token, time.time() + tokens.expires_in)

    @property
    def expiring(self) -> bool:
        return time.time() >= self.expires_at - EXPIRY_MARGIN


class TokenStore(Protocol):
    """Where a session's tokens live. `lock` serialises refreshes for that session."""

    @property
    def lock(self) -> asyncio.Lock: ...

    def get(self) -> StoredTokens | None: ...

    def set(self, tokens: StoredTokens | None) -> None: ...


_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def session_lock(key: str) -> asyncio.Lock:
    """One lock per session key, shared by every request and browser tab of that session."""
    lock = _locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[key] = lock
    return lock


class MappingTokenStore:
    """Keeps tokens in a dict-like store under one key, e.g. NiceGUI's server-side
    `app.storage.user`, with a lock shared by everything using the same `session_key`."""

    KEY = "tokens"

    def __init__(self, data: MutableMapping[str, Any], session_key: str) -> None:
        self._data = data
        self._lock = session_lock(session_key)

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock

    def get(self) -> StoredTokens | None:
        raw = self._data.get(self.KEY)
        if not isinstance(raw, dict):
            return None
        try:
            return StoredTokens(
                str(raw["access_token"]), str(raw["refresh_token"]), float(raw["expires_at"])
            )
        except (KeyError, TypeError, ValueError):
            return None

    def set(self, tokens: StoredTokens | None) -> None:
        if tokens is None:
            self._data.pop(self.KEY, None)
        else:
            self._data[self.KEY] = {
                "access_token": tokens.access_token,
                "refresh_token": tokens.refresh_token,
                "expires_at": tokens.expires_at,
            }


class MemoryTokenStore(MappingTokenStore):
    def __init__(self) -> None:
        super().__init__({}, f"memory-{uuid.uuid4()}")


# -- client ------------------------------------------------------------------------------------


def _body(**fields: Any) -> dict[str, Any]:
    """A request body without the fields left as None (PATCH: unchanged)."""
    return {key: value for key, value in fields.items() if value is not None}


class EchoBookApi:
    def __init__(
        self,
        base_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
        tokens: TokenStore | None = None,
        device_name: str = "",
    ) -> None:
        self._client = httpx.AsyncClient(base_url=base_url, timeout=15.0, transport=transport)
        self.tokens: TokenStore = tokens or MemoryTokenStore()
        self.device_name = device_name[:128]

    async def __aenter__(self) -> EchoBookApi:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def signed_in(self) -> bool:
        return self.tokens.get() is not None

    # -- plumbing ------------------------------------------------------------------------------

    async def _send(self, method: str, path: str, json: Any, token: str | None) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            return await self._client.request(method, PREFIX + path, json=json, headers=headers)
        except httpx.TimeoutException:
            raise ApiError(0, "the server didn't answer in time") from None
        except httpx.TransportError:
            raise ApiError(0, "can't reach the server") from None

    async def _request(
        self,
        method: str,
        path: str,
        json: Any = None,
        *,
        auth: bool = True,
        retry: bool = True,
    ) -> httpx.Response:
        """Send a request. With `auth`, attach the access token, refreshing it first if it is
        about to expire, and on a 401 refresh once and retry (unless `retry` is off: requests
        that check a password or code answer 401 for a wrong one, and retrying would count it
        twice toward the lockout)."""
        token = None
        if auth:
            token = (await self._current()).access_token
        response = await self._send(method, path, json, token)
        if response.status_code == 401 and auth and retry:
            assert token is not None
            token = (await self._refresh(stale=token)).access_token
            response = await self._send(method, path, json, token)
            if response.status_code == 401:  # e.g. the account was deactivated
                self.tokens.set(None)
                raise SignInRequired(401, _detail(response))
        if response.is_error:
            raise ApiError.from_response(response)
        return response

    async def _current(self) -> StoredTokens:
        tokens = self.tokens.get()
        if tokens is None:
            raise SignInRequired(401, "sign in first")
        if tokens.expiring:
            return await self._refresh(stale=tokens.access_token)
        return tokens

    async def _refresh(self, stale: str) -> StoredTokens:
        """Swap the refresh token for new tokens, once per session however many requests ask:
        a caller that waited for the lock finds the tokens already replaced and uses those."""
        async with self.tokens.lock:
            current = self.tokens.get()
            if current is None:
                raise SignInRequired(401, "sign in first")
            if current.access_token != stale:
                return current
            response = await self._send(
                "POST", "/auth/refresh", {"refresh_token": current.refresh_token}, None
            )
            if response.status_code in (400, 401, 403, 422):
                self.tokens.set(None)
                raise SignInRequired(401, "your sign-in has expired: sign in again")
            if response.is_error:
                raise ApiError.from_response(response)
            fresh = StoredTokens.issued(Tokens.model_validate(response.json()))
            self.tokens.set(fresh)
            return fresh

    async def _get(self, path: str, model: type[M]) -> M:
        return model.model_validate((await self._request("GET", path)).json())

    async def _list(self, path: str, model: type[M]) -> list[M]:
        response = await self._request("GET", path)
        return TypeAdapter(list[model]).validate_python(response.json())  # type: ignore[valid-type]

    async def _send_json(self, method: str, path: str, body: Any, model: type[M]) -> M:
        return model.model_validate((await self._request(method, path, body)).json())

    async def events(self, path: str) -> AsyncGenerator[ServerEvent, None]:
        """Follow a Server-Sent Events stream, with the access token refreshed like any other
        request (before it runs out, and once more on a 401). Yields `ServerEvent("open")` once
        connected, then the server's events until it ends the stream. Close the generator (or
        cancel the task iterating it) to close the connection."""
        token = (await self._current()).access_token
        for attempt in range(2):
            headers = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream"}
            try:
                async with self._client.stream(
                    "GET", PREFIX + path, headers=headers, timeout=STREAM_TIMEOUT
                ) as response:
                    if response.status_code == 401 and attempt == 0:
                        await response.aclose()
                        token = (await self._refresh(stale=token)).access_token
                        continue
                    if response.is_error:
                        await response.aread()
                        if response.status_code == 401:
                            self.tokens.set(None)
                            raise SignInRequired(401, _detail(response))
                        raise ApiError.from_response(response)
                    yield ServerEvent("open")
                    async for event in parse_sse(response.aiter_lines()):
                        yield event
                    return
            except httpx.TimeoutException:
                raise ApiError(0, "the server stopped sending updates") from None
            except httpx.TransportError:
                raise ApiError(0, "can't reach the server") from None

    def _store(self, tokens: Tokens) -> None:
        self.tokens.set(StoredTokens.issued(tokens))

    # -- meta, setup and sign-in ---------------------------------------------------------------

    async def server_info(self) -> ServerInfo:
        body = (await self._request("GET", "/meta", auth=False)).json()
        return ServerInfo(
            version=body["version"],
            api_min=body["api"]["min"],
            api_max=body["api"]["max"],
            min_web=body["min_client"]["web"],
        )

    async def needs_setup(self) -> bool:
        return bool((await self._request("GET", "/setup", auth=False)).json()["needs_setup"])

    async def setup(
        self, username: str, password: str, email: str | None = None, display_name: str = ""
    ) -> User:
        """Create the first administrator (only on a server with no users)."""
        body = _body(username=username, password=password, email=email or None)
        body["display_name"] = display_name
        response = await self._request("POST", "/setup", body, auth=False)
        return User.model_validate(response.json())

    async def login(self, username: str, password: str) -> LoginResult:
        """Sign in. If the result says `mfa_required`, finish with `login_mfa`."""
        body = {"username": username, "password": password, "device_name": self.device_name}
        response = await self._request("POST", "/auth/login", body, auth=False)
        result = LoginResult.model_validate(response.json())
        if result.tokens is not None:
            self._store(result.tokens)
        return result

    async def login_mfa(self, mfa_token: str, code: str) -> None:
        body = {"mfa_token": mfa_token, "code": code.strip(), "device_name": self.device_name}
        response = await self._request("POST", "/auth/login/mfa", body, auth=False)
        self._store(Tokens.model_validate(response.json()))

    async def logout(self) -> None:
        """Sign this device out. The local session ends even if the server can't be told."""
        tokens = self.tokens.get()
        self.tokens.set(None)
        if tokens is not None:
            with contextlib.suppress(ApiError):
                await self._request(
                    "POST", "/auth/logout", {"refresh_token": tokens.refresh_token}, auth=False
                )

    # -- my account ----------------------------------------------------------------------------

    async def me(self) -> User:
        return await self._get("/me", User)

    async def update_me(self, display_name: str | None = None, email: str | None = None) -> User:
        return await self._send_json(
            "PATCH", "/me", _body(display_name=display_name, email=email), User
        )

    async def change_password(self, current_password: str, new_password: str) -> None:
        """Change the password. Other devices are signed out; this one gets new tokens."""
        body = {
            "current_password": current_password,
            "new_password": new_password,
            "device_name": self.device_name,
        }
        response = await self._request("POST", "/me/password", body, retry=False)
        self._store(Tokens.model_validate(response.json()))

    async def start_totp(self) -> TotpSetup:
        return await self._send_json("POST", "/me/totp", None, TotpSetup)

    async def confirm_totp(self, code: str) -> list[str]:
        """Turn two-factor sign-in on. Returns the recovery codes (shown only this once)."""
        response = await self._request("POST", "/me/totp/confirm", {"code": code.strip()})
        return RecoveryCodes.model_validate(response.json()).codes

    async def disable_totp(self, password: str, code: str) -> None:
        body = {"password": password, "code": code.strip()}
        await self._request("DELETE", "/me/totp", body, retry=False)

    async def regenerate_recovery_codes(self, code: str) -> list[str]:
        response = await self._request(
            "POST", "/me/recovery-codes", {"code": code.strip()}, retry=False
        )
        return RecoveryCodes.model_validate(response.json()).codes

    async def sessions(self) -> list[Session]:
        return await self._list("/me/sessions", Session)

    async def revoke_session(self, session_id: uuid.UUID) -> None:
        await self._request("DELETE", f"/me/sessions/{session_id}")

    # -- users (administrators) ----------------------------------------------------------------

    async def users(self) -> list[User]:
        return await self._list("/users", User)

    async def create_user(
        self,
        username: str,
        password: str,
        email: str | None = None,
        display_name: str = "",
        is_admin: bool = False,
    ) -> User:
        body = _body(username=username, password=password, email=email or None)
        body |= {"display_name": display_name, "is_admin": is_admin}
        return await self._send_json("POST", "/users", body, User)

    async def user(self, user_id: uuid.UUID) -> User:
        return await self._get(f"/users/{user_id}", User)

    async def update_user(
        self,
        user_id: uuid.UUID,
        *,
        display_name: str | None = None,
        email: str | None = None,
        is_admin: bool | None = None,
        is_active: bool | None = None,
        password: str | None = None,
    ) -> User:
        body = _body(
            display_name=display_name,
            email=email,
            is_admin=is_admin,
            is_active=is_active,
            password=password,
        )
        return await self._send_json("PATCH", f"/users/{user_id}", body, User)

    async def delete_user(self, user_id: uuid.UUID) -> None:
        await self._request("DELETE", f"/users/{user_id}")

    # -- organizations -------------------------------------------------------------------------

    async def orgs(self) -> list[Org]:
        return await self._list("/orgs", Org)

    async def create_org(self, name: str, slug: str) -> Org:
        return await self._send_json("POST", "/orgs", {"name": name, "slug": slug}, Org)

    async def org(self, org_id: uuid.UUID) -> Org:
        return await self._get(f"/orgs/{org_id}", Org)

    async def update_org(
        self, org_id: uuid.UUID, *, name: str | None = None, require_mfa: bool | None = None
    ) -> Org:
        body = _body(name=name, require_mfa=require_mfa)
        return await self._send_json("PATCH", f"/orgs/{org_id}", body, Org)

    async def delete_org(self, org_id: uuid.UUID) -> None:
        await self._request("DELETE", f"/orgs/{org_id}")

    async def members(self, org_id: uuid.UUID) -> list[Member]:
        return await self._list(f"/orgs/{org_id}/members", Member)

    async def add_member(self, org_id: uuid.UUID, username: str, role: Role = "member") -> Member:
        body = {"username": username, "role": role}
        return await self._send_json("POST", f"/orgs/{org_id}/members", body, Member)

    async def set_role(self, org_id: uuid.UUID, user_id: uuid.UUID, role: Role) -> Member:
        path = f"/orgs/{org_id}/members/{user_id}"
        return await self._send_json("PATCH", path, {"role": role}, Member)

    async def remove_member(self, org_id: uuid.UUID, user_id: uuid.UUID) -> None:
        await self._request("DELETE", f"/orgs/{org_id}/members/{user_id}")

    async def groups(self, org_id: uuid.UUID) -> list[Group]:
        return await self._list(f"/orgs/{org_id}/groups", Group)

    async def create_group(self, org_id: uuid.UUID, name: str) -> Group:
        return await self._send_json("POST", f"/orgs/{org_id}/groups", {"name": name}, Group)

    async def rename_group(self, org_id: uuid.UUID, group_id: uuid.UUID, name: str) -> Group:
        path = f"/orgs/{org_id}/groups/{group_id}"
        return await self._send_json("PATCH", path, {"name": name}, Group)

    async def delete_group(self, org_id: uuid.UUID, group_id: uuid.UUID) -> None:
        await self._request("DELETE", f"/orgs/{org_id}/groups/{group_id}")

    async def group_members(self, org_id: uuid.UUID, group_id: uuid.UUID) -> list[GroupMember]:
        return await self._list(f"/orgs/{org_id}/groups/{group_id}/members", GroupMember)

    async def add_group_member(
        self, org_id: uuid.UUID, group_id: uuid.UUID, user_id: uuid.UUID
    ) -> None:
        await self._request("PUT", f"/orgs/{org_id}/groups/{group_id}/members/{user_id}")

    async def remove_group_member(
        self, org_id: uuid.UUID, group_id: uuid.UUID, user_id: uuid.UUID
    ) -> None:
        await self._request("DELETE", f"/orgs/{org_id}/groups/{group_id}/members/{user_id}")

    # -- storage -------------------------------------------------------------------------------

    async def storage(self) -> list[Storage]:
        """Locations you can keep repos on (administrators see all of them)."""
        return await self._list("/storage", Storage)

    async def create_storage(self, name: str, root: str, quota_bytes: int | None = None) -> Storage:
        """Add a filesystem location (administrators). The server probes it first."""
        body = _body(name=name, kind="fs", config={"root": root}, quota_bytes=quota_bytes)
        return await self._send_json("POST", "/storage", body, Storage)

    async def storage_location(self, location_id: uuid.UUID) -> Storage:
        return await self._get(f"/storage/{location_id}", Storage)

    async def update_storage(
        self,
        location_id: uuid.UUID,
        *,
        name: str | None = None,
        quota_bytes: int | None = None,
        clear_quota: bool = False,
    ) -> Storage:
        body = _body(name=name, quota_bytes=quota_bytes) | {"clear_quota": clear_quota}
        return await self._send_json("PATCH", f"/storage/{location_id}", body, Storage)

    async def check_storage(self, location_id: uuid.UUID) -> Storage:
        return await self._send_json("POST", f"/storage/{location_id}/check", None, Storage)

    async def delete_storage(self, location_id: uuid.UUID) -> None:
        await self._request("DELETE", f"/storage/{location_id}")

    async def grants(self, location_id: uuid.UUID) -> list[Grant]:
        return await self._list(f"/storage/{location_id}/grants", Grant)

    async def add_grant(
        self,
        location_id: uuid.UUID,
        *,
        user_id: uuid.UUID | None = None,
        group_id: uuid.UUID | None = None,
        org_id: uuid.UUID | None = None,
        quota_bytes: int | None = None,
    ) -> Grant:
        body = _body(
            user_id=str(user_id) if user_id else None,
            group_id=str(group_id) if group_id else None,
            org_id=str(org_id) if org_id else None,
            quota_bytes=quota_bytes,
        )
        return await self._send_json("POST", f"/storage/{location_id}/grants", body, Grant)

    async def update_grant(
        self,
        location_id: uuid.UUID,
        grant_id: uuid.UUID,
        *,
        quota_bytes: int | None = None,
        clear_quota: bool = False,
    ) -> Grant:
        body = _body(quota_bytes=quota_bytes) | {"clear_quota": clear_quota}
        path = f"/storage/{location_id}/grants/{grant_id}"
        return await self._send_json("PATCH", path, body, Grant)

    async def remove_grant(self, location_id: uuid.UUID, grant_id: uuid.UUID) -> None:
        await self._request("DELETE", f"/storage/{location_id}/grants/{grant_id}")

    # -- jobs ----------------------------------------------------------------------------------

    async def jobs(
        self,
        *,
        everyone: bool = False,
        status: JobStatus | None = None,
        kind: str | None = None,
        limit: int = 100,
        before: uuid.UUID | None = None,
    ) -> list[Job]:
        """Your jobs, newest first; administrators can ask for every user's (`everyone`). For
        the next page, pass the last id you got as `before`."""
        query = _body(
            all="true" if everyone else None,
            status=status,
            kind=kind,
            limit=limit,
            before=str(before) if before else None,
        )
        return await self._list(f"/jobs?{urlencode(query)}", Job)

    async def job(self, job_id: uuid.UUID) -> JobDetail:
        return await self._get(f"/jobs/{job_id}", JobDetail)

    async def cancel_job(self, job_id: uuid.UUID) -> JobDetail:
        """Cancel a job; a running one stops at its next checkpoint (`requested` says so)."""
        return await self._send_json("POST", f"/jobs/{job_id}/cancel", None, JobDetail)

    async def pause_job(self, job_id: uuid.UUID) -> JobDetail:
        """Hold a queued job, or pause a running one at its next checkpoint."""
        return await self._send_json("POST", f"/jobs/{job_id}/pause", None, JobDetail)

    async def resume_job(self, job_id: uuid.UUID) -> JobDetail:
        """Queue a paused or waiting job again, or withdraw a pause that hasn't happened yet."""
        return await self._send_json("POST", f"/jobs/{job_id}/resume", None, JobDetail)

    async def retry_job(self, job_id: uuid.UUID) -> JobDetail:
        """Queue a failed or cancelled job again. Tasks that finished aren't done again."""
        return await self._send_json("POST", f"/jobs/{job_id}/retry", None, JobDetail)

    async def reorder_job(self, job_id: uuid.UUID, priority: int) -> JobDetail:
        """Set a job's priority (higher runs first). See `Job.priority_range` for the rules."""
        body = {"priority": priority}
        return await self._send_json("POST", f"/jobs/{job_id}/reorder", body, JobDetail)

    def job_events(self, everyone: bool = False) -> AsyncGenerator[ServerEvent, None]:
        """Changes to your jobs (or every job) from the moment of connecting: read the list
        after the `open` event. `job` events carry a `Job`."""
        return self.events("/jobs/events" + ("?all=true" if everyone else ""))

    def job_detail_events(self, job_id: uuid.UUID) -> AsyncGenerator[ServerEvent, None]:
        """One job's current state at once, then every change. `job` events carry a
        `JobDetail`; `gone` means it no longer exists (or is no longer yours)."""
        return self.events(f"/jobs/{job_id}/events")

    # -- repos ---------------------------------------------------------------------------------

    async def repos(self) -> list[Repo]:
        return await self._list("/repos", Repo)

    async def create_repo(
        self,
        name: str,
        location_id: uuid.UUID,
        *,
        org_id: uuid.UUID | None = None,
        description: str = "",
        path_template: str | None = None,
    ) -> Repo:
        body = _body(
            name=name,
            location_id=str(location_id),
            org_id=str(org_id) if org_id else None,
            description=description,
            path_template=path_template or None,
        )
        return await self._send_json("POST", "/repos", body, Repo)

    async def repo(self, repo_id: uuid.UUID) -> Repo:
        return await self._get(f"/repos/{repo_id}", Repo)

    async def update_repo(
        self,
        repo_id: uuid.UUID,
        *,
        name: str | None = None,
        description: str | None = None,
        path_template: str | None = None,
        dlna_enabled: bool | None = None,
    ) -> Repo:
        body = _body(
            name=name,
            description=description,
            path_template=path_template,
            dlna_enabled=dlna_enabled,
        )
        return await self._send_json("PATCH", f"/repos/{repo_id}", body, Repo)

    async def delete_repo(self, repo_id: uuid.UUID) -> None:
        await self._request("DELETE", f"/repos/{repo_id}")

    async def shares(self, repo_id: uuid.UUID) -> list[Share]:
        return await self._list(f"/repos/{repo_id}/shares", Share)

    async def add_share(
        self,
        repo_id: uuid.UUID,
        *,
        username: str | None = None,
        group_id: uuid.UUID | None = None,
        permission: Permission = "read",
    ) -> Share:
        body = _body(
            username=username, group_id=str(group_id) if group_id else None, permission=permission
        )
        return await self._send_json("POST", f"/repos/{repo_id}/shares", body, Share)

    async def update_share(
        self, repo_id: uuid.UUID, share_id: uuid.UUID, permission: Permission
    ) -> Share:
        path = f"/repos/{repo_id}/shares/{share_id}"
        return await self._send_json("PATCH", path, {"permission": permission}, Share)

    async def remove_share(self, repo_id: uuid.UUID, share_id: uuid.UUID) -> None:
        await self._request("DELETE", f"/repos/{repo_id}/shares/{share_id}")
