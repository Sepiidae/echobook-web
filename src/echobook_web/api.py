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
from urllib.parse import quote, urlencode

import httpx
from pydantic import BaseModel, SecretStr, TypeAdapter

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

    def __init__(
        self, status: int, detail: str, retry_after: int | None = None, body: Any = None
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.retry_after = retry_after
        self.body = body  # the answer's JSON, when it had some

    @property
    def message(self) -> str:
        text = self.detail[:1].upper() + self.detail[1:]
        if self.retry_after and self.status == 429:
            text += f". Try again in {_duration(self.retry_after)}."
        return text

    @classmethod
    def from_response(cls, response: httpx.Response) -> ApiError:
        detail = _detail(response)
        retry_after = None
        if response.status_code in (429, 503):  # 503: e.g. a catalog still being prepared
            try:
                retry_after = int(response.headers.get("Retry-After", ""))
            except ValueError:
                retry_after = None
        try:
            body = response.json()
        except ValueError:
            body = None
        return cls(response.status_code, detail, retry_after, body)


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


# Whether the server can hide a book from Continue (Sepiidae/echobook-server#87, in server 0.5).
# Pages draw the X on Continue cards only when this is true.
CAN_HIDE_FROM_CONTINUE = True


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


class OpdsSettings(BaseModel):
    enabled: bool
    feed_path: str = "/opds"  # OPDS 1.2 (Atom), on the server's public origin
    feed_v2_path: str = "/opds/v2"  # OPDS 2.0 (JSON)


class AppPassword(BaseModel):
    """A password a reading app signs in to the OPDS catalog with (never the account's)."""

    id: uuid.UUID
    name: str
    scopes: list[str] = []
    created_at: datetime
    last_used_at: datetime | None = None


class AppPasswordCreated(AppPassword):
    # Sent this once. A SecretStr, so it never shows in a repr, a log line or a traceback.
    password: SecretStr
    username: str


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
    # Uploads go straight into the library when their metadata is confident and unique.
    auto_approve: bool = False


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

    # -- reading apps (OPDS) -------------------------------------------------------------------

    async def opds_settings(self) -> OpdsSettings:
        """Whether the server's OPDS catalog is on, and its paths. Anyone signed in may ask."""
        return await self._get("/opds/settings", OpdsSettings)

    async def update_opds_settings(self, enabled: bool) -> OpdsSettings:
        """Turn the OPDS catalog on or off (administrators)."""
        return await self._send_json("PUT", "/opds/settings", {"enabled": enabled}, OpdsSettings)

    async def app_passwords(self) -> list[AppPassword]:
        """The user's app passwords, newest first (their values are never sent again)."""
        return await self._list("/me/app-passwords", AppPassword)

    async def create_app_password(self, name: str) -> AppPasswordCreated:
        """A new app password; the answer holds it this one time. 409 past the limit (50)."""
        return await self._send_json(
            "POST", "/me/app-passwords", {"name": name}, AppPasswordCreated
        )

    async def revoke_app_password(self, app_password_id: uuid.UUID) -> None:
        await self._request("DELETE", f"/me/app-passwords/{app_password_id}")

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
        auto_approve: bool | None = None,
    ) -> Repo:
        body = _body(
            name=name,
            description=description,
            path_template=path_template,
            dlna_enabled=dlna_enabled,
            auto_approve=auto_approve,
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

    # -- ingest: upload and review (M2) --------------------------------------------------------

    async def create_upload(
        self, repo_id: uuid.UUID, name: str, files: list[tuple[str, int]]
    ) -> IngestItemDetail:
        """Start uploading one book (a file, or every file of a folder). 413: too large for the
        server, or over the quota left for the repo."""
        body = {
            "repo_id": str(repo_id),
            "name": name,
            "files": [{"path": path, "size": size} for path, size in files],
        }
        response = await self._request("POST", "/ingest", body)
        return IngestItemDetail.model_validate(response.json())

    async def put_chunk(
        self,
        item_id: uuid.UUID,
        position: int,
        offset: int,
        content: AsyncIterator[bytes] | bytes,
        length: int | None = None,
    ) -> IngestFile:
        """Send bytes of one file from `offset`, streamed through without being held. A wrong
        offset raises `UploadConflict` with the right one. The body can't be sent twice, so on
        a 401 the tokens are refreshed and the caller sends the chunk again."""
        token = (await self._current()).access_token
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream"}
        if length is not None:
            headers["Content-Length"] = str(length)
        path = f"{PREFIX}/ingest/{item_id}/files/{position}?offset={offset}"
        try:
            response = await self._client.put(path, content=content, headers=headers)
        except httpx.TimeoutException:
            raise ApiError(0, "the server didn't answer in time") from None
        except httpx.TransportError:
            raise ApiError(0, "can't reach the server") from None
        if response.status_code == 401:
            await self._refresh(stale=token)
            raise ApiError(0, "the sign-in was renewed: send the chunk again")
        if response.status_code == 409 and response.headers.get("Upload-Offset", "").isdigit():
            raise UploadConflict(_detail(response), int(response.headers["Upload-Offset"]))
        if response.is_error:
            raise ApiError.from_response(response)
        return IngestFile.model_validate(response.json())

    async def complete_upload(self, item_id: uuid.UUID) -> IngestItemDetail:
        """Every byte is there: the identify job starts (`job_id`)."""
        response = await self._request("POST", f"/ingest/{item_id}/complete")
        return IngestItemDetail.model_validate(response.json())

    async def ingest_items(
        self,
        *,
        repo_id: uuid.UUID | None = None,
        status: IngestStatus | None = None,
        limit: int = 100,
        offset: int = 0,
        sort: IngestSort | None = None,
    ) -> IngestPage:
        """Items in repos you may write to, oldest first unless `sort` says otherwise."""
        path = "/ingest" + _query(
            repo_id=repo_id, status=status, limit=limit, offset=offset, sort=sort
        )
        return IngestPage.model_validate((await self._request("GET", path)).json())

    async def ingest_item(self, item_id: uuid.UUID) -> IngestItemDetail:
        response = await self._request("GET", f"/ingest/{item_id}")
        return IngestItemDetail.model_validate(response.json())

    async def edit_proposal(self, item_id: uuid.UUID, proposed: BookMetadata) -> IngestItemDetail:
        body = proposed.model_dump(mode="json")
        response = await self._request("PUT", f"/ingest/{item_id}/proposal", body)
        return IngestItemDetail.model_validate(response.json())

    async def approve(
        self,
        item_id: uuid.UUID,
        proposed: BookMetadata | None = None,
        book_id: uuid.UUID | None = None,
    ) -> IngestItemDetail:
        """Approve (409 if someone else already did). With `book_id`, the files join that
        book."""
        body = _body(
            proposed=proposed.model_dump(mode="json") if proposed else None,
            book_id=str(book_id) if book_id else None,
        )
        response = await self._request("POST", f"/ingest/{item_id}/approve", body)
        return IngestItemDetail.model_validate(response.json())

    async def reject(self, item_id: uuid.UUID) -> IngestItemDetail:
        """Reject an item waiting for review, or abandon an upload."""
        response = await self._request("POST", f"/ingest/{item_id}/reject")
        return IngestItemDetail.model_validate(response.json())

    # Bulk review: each item is handled on its own and reported in `results`.

    async def approve_many(
        self, ids: list[uuid.UUID], *, include_duplicates: bool = False
    ) -> BulkOutcome:
        """Approve up to 500 items with their current proposals. Possible duplicates are
        skipped unless `include_duplicates`."""
        body = {"ids": [str(i) for i in ids], "include_duplicates": include_duplicates}
        return await self._send_json("POST", "/ingest/approve", body, BulkOutcome)

    async def reject_many(self, ids: list[uuid.UUID]) -> BulkOutcome:
        """Reject up to 500 items."""
        body = {"ids": [str(i) for i in ids]}
        return await self._send_json("POST", "/ingest/reject", body, BulkOutcome)

    # -- library (M2) --------------------------------------------------------------------------

    async def books(
        self,
        repo_id: uuid.UUID,
        *,
        q: str | None = None,
        author_id: uuid.UUID | None = None,
        series_id: uuid.UUID | None = None,
        format: str | None = None,
        sort: BookSort = "title",
        limit: int = 50,
        offset: int = 0,
    ) -> BookPage:
        path = f"/repos/{repo_id}/books" + _query(
            q=q,
            author_id=author_id,
            series_id=series_id,
            format=format,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        return BookPage.model_validate((await self._request("GET", path)).json())

    async def authors(
        self,
        repo_id: uuid.UUID,
        *,
        q: str | None = None,
        role: ContributorRole | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> AuthorPage:
        path = f"/repos/{repo_id}/authors" + _query(q=q, role=role, limit=limit, offset=offset)
        return AuthorPage.model_validate((await self._request("GET", path)).json())

    async def series(
        self, repo_id: uuid.UUID, *, q: str | None = None, limit: int = 100, offset: int = 0
    ) -> SeriesPage:
        path = f"/repos/{repo_id}/series" + _query(q=q, limit=limit, offset=offset)
        return SeriesPage.model_validate((await self._request("GET", path)).json())

    async def book(self, book_id: uuid.UUID) -> BookDetail:
        return BookDetail.model_validate((await self._request("GET", f"/books/{book_id}")).json())

    async def update_book(
        self, book_id: uuid.UUID, changes: BookMetadata, *, move_files: bool = True
    ) -> BookEdited:
        """Save a book's metadata. If its folder changes, the files move in a job
        (`move_job_id`), unless `move_files` is off."""
        body = changes.model_dump(mode="json") | {"move_files": move_files}
        if not body.get("title"):
            body.pop("title", None)
        response = await self._request("PATCH", f"/books/{book_id}", body)
        return BookEdited.model_validate(response.json())

    async def delete_book(self, book_id: uuid.UUID) -> None:
        """Delete a book and its files (manage permission)."""
        await self._request("DELETE", f"/books/{book_id}")

    async def hide_from_continue(self, book_id: uuid.UUID) -> None:
        """Take a book off the caller's Continue list, on every device, until there is new
        progress on it (Sepiidae/echobook-server#87)."""
        await self._request("DELETE", f"/me/continue/{book_id}")

    @contextlib.asynccontextmanager
    async def download(
        self, path: str, headers: dict[str, str] | None = None
    ) -> AsyncIterator[httpx.Response]:
        """A streamed GET of binary content (`/books/{id}/files/{fid}`, covers), with the
        token refreshed like any other request. The response is handed over whatever its status
        (the caller passes 206, 304 and 416 on); only 401 is handled here."""
        token = (await self._current()).access_token
        for attempt in range(2):
            sent = {**(headers or {}), "Authorization": f"Bearer {token}"}
            try:
                async with self._client.stream("GET", PREFIX + path, headers=sent) as response:
                    if response.status_code == 401 and attempt == 0:
                        await response.aclose()
                        token = (await self._refresh(stale=token)).access_token
                        continue
                    yield response
                    return
            except httpx.TimeoutException:
                raise ApiError(0, "the server didn't answer in time") from None
            except httpx.TransportError:
                raise ApiError(0, "can't reach the server") from None

    # -- public-domain catalogs (Discover) ----------------------------------------------------

    async def catalogs(self) -> list[Catalog]:
        """The catalogs that are turned on (administrators also get those turned off)."""
        return await self._list("/catalogs", Catalog)

    async def catalog_search(self, slug: str, q: str = "", page: int = 1) -> CatalogPage:
        """Books matching `q`, a page at a time; without `q`, a browsable catalog's newest.
        An `ApiError` with status 503 (and `retry_after`) means the catalog is being prepared."""
        return await self._get(
            f"/catalogs/{_slug(slug)}/search" + _query(q=q, page=page), CatalogPage
        )

    async def catalog_entry(self, slug: str, entry_id: str) -> CatalogEntry:
        """One book, with every format it can be downloaded in (best first)."""
        return await self._get(
            f"/catalogs/{_slug(slug)}/entries/{_entry_path(entry_id)}", CatalogEntry
        )

    async def catalog_add(
        self, slug: str, entry_id: str, repo_id: uuid.UUID, url: str | None = None
    ) -> CatalogAdded:
        """Queue the download of a book into a repo; it then waits for review like an upload."""
        body = _body(entry_id=entry_id, repo_id=str(repo_id), url=url)
        return await self._send_json("POST", f"/catalogs/{_slug(slug)}/add", body, CatalogAdded)

    async def catalog_settings(self) -> CatalogSettings:
        """Administrators only."""
        return await self._get("/catalogs/settings", CatalogSettings)

    async def update_catalog_settings(
        self,
        enabled: dict[str, bool] | None = None,
        patron_email: str | None = None,
        *,
        clear_patron: bool = False,
    ) -> CatalogSettings:
        """Turn catalogs on or off and set (or, with `clear_patron`, remove) the Standard Ebooks
        Patrons Circle address. What is left out stays as it is."""
        body: dict[str, Any] = _body(enabled=enabled, standard_ebooks_patron_email=patron_email)
        if clear_patron:
            body["standard_ebooks_patron_email"] = None
        return await self._send_json("PUT", "/catalogs/settings", body, CatalogSettings)

    async def refresh_gutenberg(self) -> Job:
        """Download Project Gutenberg's catalog again now; 409 if a refresh is on its way."""
        return await self._send_json("POST", "/catalogs/gutenberg/refresh", None, Job)

    # -- reading and listening (M3) -----------------------------------------------------------

    async def progress(self, book_id: uuid.UUID) -> Progress | None:
        """The user's place in a book, or None if they haven't started it."""
        try:
            return await self._get(f"/books/{book_id}/progress", Progress)
        except ApiError as exc:
            if exc.status == 404 and not isinstance(exc, SignInRequired):
                # No progress yet, unless the book itself is missing.
                await self.book(book_id)
                return None
            raise

    async def save_progress(self, book_id: uuid.UUID, body: dict[str, Any]) -> Progress:
        """Save the user's place (`ProgressIn`). Raises `ProgressConflict` (409) when another
        device saved after `base_updated_at`."""
        try:
            return await self._send_json("PUT", f"/books/{book_id}/progress", body, Progress)
        except ApiError as exc:
            if exc.status == 409 and isinstance(exc.body, dict):
                current = exc.body.get("current")
                if isinstance(current, dict):
                    raise ProgressConflict(exc.detail, Progress.model_validate(current)) from None
            raise

    async def continue_reading(self, limit: int = 20) -> list[ContinueItem]:
        """Books the user is part way through, most recent first."""
        return await self._list(f"/me/continue{_query(limit=limit)}", ContinueItem)

    async def bookmarks(self, book_id: uuid.UUID) -> list[Bookmark]:
        """The user's bookmarks and highlights in a book."""
        found = await self._list(f"/books/{book_id}/bookmarks", Bookmark)
        return [b for b in found if not b.deleted]

    async def add_bookmark(self, book_id: uuid.UUID, body: dict[str, Any]) -> Bookmark:
        return await self._send_json("POST", f"/books/{book_id}/bookmarks", body, Bookmark)

    async def update_bookmark(
        self, book_id: uuid.UUID, bookmark_id: uuid.UUID, body: dict[str, Any]
    ) -> Bookmark:
        path = f"/books/{book_id}/bookmarks/{bookmark_id}"
        return await self._send_json("PATCH", path, body, Bookmark)

    async def delete_bookmark(self, book_id: uuid.UUID, bookmark_id: uuid.UUID) -> None:
        await self._request("DELETE", f"/books/{book_id}/bookmarks/{bookmark_id}")

    async def sync_map(self, book_id: uuid.UUID) -> dict[str, Any] | None:
        """The book's read-along map (anchors pairing audio with text), or None without one."""
        try:
            body = (await self._request("GET", f"/books/{book_id}/sync")).json()
        except ApiError as exc:
            if exc.status == 404 and not isinstance(exc, SignInRequired):
                return None
            raise
        return body if isinstance(body, dict) else None

    async def comic_pages(self, book_id: uuid.UUID, file_id: uuid.UUID) -> list[ComicPage]:
        """A CBZ's page images in reading order."""
        return await self._list(f"/books/{book_id}/files/{file_id}/pages", ComicPage)


# -- ingest and library (M2) -------------------------------------------------------------------
#
# Models for uploading books, reviewing what the server found, and browsing the library. The
# calls are the last methods of `EchoBookApi` above.

IngestStatus = Literal[
    "uploading",
    "identifying",
    "needs_review",
    "approved",
    "organizing",
    "done",
    "failed",
    "rejected",
]
ContributorRole = Literal["author", "narrator", "editor", "illustrator", "translator"]
CONTRIBUTOR_ROLES: tuple[ContributorRole, ...] = (
    "author",
    "narrator",
    "editor",
    "illustrator",
    "translator",
)
BookSort = Literal["title", "-title", "added", "-added", "author", "-author", "series", "published"]
CoverSize = Literal["thumbnail", "original"]


class UploadConflict(ApiError):
    """A chunk was sent at the wrong offset: `offset` is where the server wants the next one."""

    def __init__(self, detail: str, offset: int) -> None:
        super().__init__(409, detail)
        self.offset = offset


class Contributor(BaseModel):
    name: str
    sort_name: str | None = None
    role: ContributorRole = "author"


class BookMetadata(BaseModel):
    """What a reviewer can set (the server's `BookMetadata`)."""

    title: str = ""
    subtitle: str | None = None
    sort_title: str | None = None
    contributors: list[Contributor] = []
    series: str | None = None
    series_index: float | None = None
    language: str | None = None
    publisher: str | None = None
    published: str | None = None  # YYYY, YYYY-MM or YYYY-MM-DD
    description: str | None = None
    identifiers: dict[str, str] = {}
    subjects: list[str] = []


class IngestFile(BaseModel):
    position: int
    path: str
    size: int
    received: int
    format: str | None
    role: Literal["book", "cover", "skipped", "archive"] | None

    @property
    def complete(self) -> bool:
        return self.received >= self.size


class Duplicate(BaseModel):
    book_id: uuid.UUID
    title: str
    reasons: list[str]


class IngestItem(BaseModel):
    id: uuid.UUID
    repo_id: uuid.UUID
    uploader_id: uuid.UUID
    source: str
    status: IngestStatus
    name: str
    total_size: int
    received: int
    expires_at: datetime | None
    job_id: uuid.UUID | None
    book_id: uuid.UUID | None
    proposed: BookMetadata | None
    confidence: float | None
    duplicates: list[Duplicate]
    has_cover: bool
    error: str
    created_at: datetime
    updated_at: datetime
    formats: list[str] = []  # of its book files, once identified
    has_duplicates: bool = False


class IngestItemDetail(IngestItem):
    files: list[IngestFile]
    detected: dict[str, Any] | None
    chunk_bytes: int


class IngestPage(BaseModel):
    items: list[IngestItem]
    total: int


IngestSort = Literal["created", "-created", "confidence", "-confidence", "name", "-name"]
BulkOutcomeName = Literal["ok", "conflict", "not_found", "skipped", "error"]


class BulkItemResult(BaseModel):
    id: uuid.UUID
    outcome: BulkOutcomeName
    detail: str
    status: IngestStatus | None
    job_id: uuid.UUID | None  # an approval's organise job


class BulkOutcome(BaseModel):
    results: list[BulkItemResult]
    ok: int
    conflict: int
    not_found: int
    skipped: int
    error: int


class Person(BaseModel):
    id: uuid.UUID
    name: str
    sort_name: str
    role: ContributorRole


class SeriesRef(BaseModel):
    id: uuid.UUID
    name: str
    index: float | None


class BookFile(BaseModel):
    id: uuid.UUID
    name: str
    position: int
    format: str
    media_type: str
    size: int
    sha256: str
    duration_ms: int | None
    page_count: int | None
    chapters: list[dict[str, Any]]
    toc: list[dict[str, Any]]
    media_overlays: bool

    @property
    def is_audio(self) -> bool:
        return self.media_type.startswith("audio/")


class CoverInfo(BaseModel):
    kind: CoverSize
    media_type: str
    width: int | None
    height: int | None


class Book(BaseModel):
    id: uuid.UUID
    repo_id: uuid.UUID
    title: str
    subtitle: str | None
    sort_title: str
    contributors: list[Person]
    series: SeriesRef | None
    language: str | None
    published: str | None
    formats: list[str]
    duration_ms: int | None
    has_cover: bool
    created_at: datetime
    updated_at: datetime

    def people(self, role: ContributorRole = "author") -> list[Person]:
        return [p for p in self.contributors if p.role == role]


class BookDetail(Book):
    status: Literal["organizing", "ready", "deleting"]
    description: str | None
    publisher: str | None
    identifiers: dict[str, str]
    subjects: list[str]
    folder: str
    files: list[BookFile]
    covers: list[CoverInfo]

    def metadata(self) -> BookMetadata:
        """The book's metadata in the shape the edit form uses."""
        return BookMetadata(
            title=self.title,
            subtitle=self.subtitle,
            sort_title=self.sort_title,
            contributors=[
                Contributor(name=p.name, sort_name=p.sort_name, role=p.role)
                for p in self.contributors
            ],
            series=self.series.name if self.series else None,
            series_index=self.series.index if self.series else None,
            language=self.language,
            publisher=self.publisher,
            published=self.published,
            description=self.description,
            identifiers=dict(self.identifiers),
            subjects=list(self.subjects),
        )


class BookEdited(BookDetail):
    move_job_id: uuid.UUID | None


class BookPage(BaseModel):
    items: list[Book]
    total: int


class Author(BaseModel):
    id: uuid.UUID
    name: str
    sort_name: str
    books: int


class AuthorPage(BaseModel):
    items: list[Author]
    total: int


class Series(BaseModel):
    id: uuid.UUID
    name: str
    books: int


class SeriesPage(BaseModel):
    items: list[Series]
    total: int


def _query(**fields: Any) -> str:
    query = urlencode({k: str(v) for k, v in fields.items() if v is not None and v != ""})
    return f"?{query}" if query else ""


# -- public-domain catalogs (Discover) ---------------------------------------------------------

CatalogKind = Literal["ebook", "audiobook"]


class Catalog(BaseModel):
    slug: str
    name: str
    homepage: str
    enabled: bool
    kinds: list[CatalogKind]
    browsable: bool  # lists its newest books when searched without a query
    full_catalog: bool  # False when only part of it can be reached; `note` says why
    note: str | None = None


class CatalogFormat(BaseModel):
    url: str  # pass back to `catalog_add` to choose this format
    media_type: str
    size: int | None = None
    title: str | None = None
    extension: str = ""


class CatalogEntry(BaseModel):
    catalog: str
    id: str  # may contain "/"
    title: str
    kind: CatalogKind
    authors: list[str] = []
    narrators: list[str] = []
    language: str | None = None
    subjects: list[str] = []
    description: str | None = None
    cover: str | None = None  # a server-relative signed link: see `media.catalog_cover_url`
    source_url: str | None = None
    rights: str | None = None
    duration_seconds: int | None = None
    related_urls: list[str] = []
    formats: list[CatalogFormat] = []  # best first; search results may leave them out


class CatalogPage(BaseModel):
    entries: list[CatalogEntry]
    page: int
    has_more: bool
    total: int | None = None


class CatalogAdded(BaseModel):
    item_id: uuid.UUID  # the ingest item, reviewed like an upload
    job_id: uuid.UUID  # the download job
    format: CatalogFormat


class CatalogIndexStatus(BaseModel):
    refreshed_at: datetime | None = None
    books: int | None = None
    error: str | None = None


class CatalogSettings(BaseModel):
    enabled: dict[str, bool]
    standard_ebooks_patron: bool  # whether a Patrons Circle address is set (never shown)
    gutenberg_index: CatalogIndexStatus
    gutenberg_refresh_hours: float = 0


def _slug(slug: str) -> str:
    return quote(slug, safe="")


def _entry_path(entry_id: str) -> str:
    """A catalog entry id for the URL path: it may hold "/", but no empty or dot segments."""
    parts = entry_id.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ApiError(404, "the catalog has no such book")
    return "/".join(quote(part, safe="") for part in parts)


# -- reading and listening (M3) ----------------------------------------------------------------
#
# Locators (where in a book) are JSON objects with a `type`: epub `{href, progression,
# total_progression, fragment?, char?}`, pdf and comic `{page}` (1-based), audio `{file_id, ms}`.
# They are passed through as they are: the browser makes and reads them (static/reader/core.js).


class Progress(BaseModel):
    book_id: uuid.UUID
    file_id: uuid.UUID | None = None
    locator: dict[str, Any] | None = None
    percent: float = 0.0
    finished: bool = False
    audio_file_id: uuid.UUID | None = None
    audio_seconds: float | None = None
    audio_total_seconds: float | None = None
    device_name: str = ""
    updated_at: datetime
    # From echobook-server#88; older servers leave them out (see `fractions`).
    read_fraction: float | None = None
    listen_fraction: float | None = None
    hidden_at: datetime | None = None

    def fractions(self, duration_ms: int | None = None) -> tuple[float | None, float | None]:
        """How far the user has read and listened (0..1, None if not at all): the server's
        `read_fraction` and `listen_fraction` when it sends them, else worked out the way the
        server does from `percent`, the locator's type and the audio position."""
        kind = (self.locator or {}).get("type")
        read = self.read_fraction
        if read is None and kind in ("epub", "pdf", "comic"):
            read = self.percent
        listen = self.listen_fraction
        if listen is None and self.audio_total_seconds is not None and duration_ms:
            listen = self.audio_total_seconds * 1000 / duration_ms
        if listen is None and kind == "audio":
            listen = self.percent
        return _fraction(read), _fraction(listen)


def _fraction(value: float | None) -> float | None:
    return None if value is None else min(1.0, max(0.0, float(value)))


class ProgressConflict(ApiError):
    """Another device saved the user's place after the one this device last saw: `current`."""

    def __init__(self, detail: str, current: Progress) -> None:
        super().__init__(409, detail)
        self.current = current


class ContinueBook(BaseModel):
    id: uuid.UUID
    repo_id: uuid.UUID
    title: str
    subtitle: str | None = None
    contributors: list[Person] = []
    formats: list[str] = []
    duration_ms: int | None = None
    has_cover: bool = False


class ContinueItem(BaseModel):
    book: ContinueBook
    progress: Progress


BookmarkKind = Literal["bookmark", "highlight"]


class Bookmark(BaseModel):
    id: uuid.UUID
    book_id: uuid.UUID
    kind: BookmarkKind
    file_id: uuid.UUID | None = None
    locator: dict[str, Any] | None = None
    end_locator: dict[str, Any] | None = None
    text: str | None = None
    note: str | None = None
    color: str | None = None
    created_at: datetime
    updated_at: datetime | None = None
    deleted: bool = False


class ComicPage(BaseModel):
    index: int
    path: str
    media_type: str
    size: int | None = None
    width: int | None = None
    height: int | None = None
