"""Routes through which the browser reaches book files, covers and uploads.

The EchoBook API only takes bearer tokens, and tokens never leave this server, so the browser
can't call it directly. These routes stand in: each one finds the browser's own session (the
signed session cookie), uses that session's tokens and nothing else, and forwards the request.
A browser without a signed-in session gets 401; a book the session's user can't see is the API's
404. Nothing is held in memory whole:

- `GET /media/books/{id}/files/{file_id}` streams a book's file, passing `Range`, `If-Range` and
  `If-None-Match` through (so `<audio>` can seek) along with 206, 304 and 416 answers.
- `GET /media/books/{id}/cover` and `GET /media/ingest/{id}/cover` stream covers.
- `GET /media/catalogs/{slug}/cover?src=...&sig=...` streams a public-domain catalog's cover. It
  only ever asks the API's own cover route, which fetches nothing but links it signed itself, so
  this is no open proxy; see `catalog_cover_url`.
- `GET /transfer/ingest/{id}` says how much of each file has arrived (to resume an upload), and
  `PUT /transfer/ingest/{id}/files/{position}?offset=N` streams one chunk from the browser on to
  the API as it arrives. `POST /transfer/ingest/{id}/complete` finishes the upload once every
  byte is in. Both writes need the `X-EchoBook-Upload: 1` header, which a cross-site form can't
  send.

What comes back is re-labelled here rather than trusted: only known book, audio and image types
keep their type (never HTML or SVG), everything else is `application/octet-stream`; only audio
and images are `inline`; and every answer says `nosniff` and forbids being framed or run.
"""

from __future__ import annotations

import contextlib
import re
import uuid
from collections.abc import AsyncIterator
from typing import Literal
from urllib.parse import parse_qs, quote, unquote, urlencode

import httpx
from fastapi import Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from nicegui import app
from starlette.background import BackgroundTask

from .api import ApiError, EchoBookApi, MappingTokenStore, SignInRequired, UploadConflict
from .config import Settings

# The only types passed on as themselves (the server's list). No HTML, no SVG, no scripts.
SAFE_TYPES = frozenset(
    {
        "application/epub+zip",
        "application/pdf",
        "application/vnd.comicbook+zip",
        "application/vnd.comicbook-rar",
        "application/x-cb7",
        "application/x-mobipocket-ebook",
        "audio/mp4",
        "audio/mpeg",
        "audio/flac",
        "audio/ogg",
        "audio/ogg; codecs=opus",
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
    }
)
INLINE_PREFIXES = ("audio/", "image/")
# Headers of the API's answer worth passing on; the rest (cookies, CSP, type) are set here.
PASSED_ON = ("content-length", "content-range", "accept-ranges", "etag", "last-modified")
# Headers of the browser's request worth passing on.
FORWARDED = ("range", "if-range", "if-none-match")
# Browsers send this on the upload chunks: a page on another site can't add it without a CORS
# preflight, which this server never answers, so chunks can only come from this site's pages.
UPLOAD_HEADER = "x-echobook-upload"
_FILENAME_STAR = re.compile(r"filename\*=UTF-8''([^;]+)", re.IGNORECASE)
_FILENAME = re.compile(r'filename="([^"]*)"', re.IGNORECASE)
_CATALOG_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_CATALOG_COVER = re.compile(r"/api/v1/catalogs/([a-z0-9][a-z0-9-]{0,39})/cover\?([^#\s]+)")


def safe_type(media_type: str) -> str:
    cleaned = media_type.strip().lower()
    return cleaned if cleaned in SAFE_TYPES else "application/octet-stream"


def filename_of(disposition: str | None) -> str:
    """The file name in a Content-Disposition header (the UTF-8 one if there is one)."""
    if disposition:
        if match := _FILENAME_STAR.search(disposition):
            return unquote(match.group(1))
        if match := _FILENAME.search(disposition):
            return match.group(1)
    return "download"


def disposition(filename: str, media_type: str, *, attachment: bool = False) -> str:
    """RFC 6266, with an ASCII fallback. Only audio and images may be shown inline."""
    inline = not attachment and media_type.startswith(INLINE_PREFIXES)
    name = filename.replace("\\", "/").rsplit("/", 1)[-1] or "download"
    ascii_name = re.sub(r"[^A-Za-z0-9 ._()-]", "_", name)[:150] or "download"
    kind = "inline" if inline else "attachment"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


def catalog_cover_url(link: str | None) -> str | None:
    """This server's route for a catalog entry's `cover` (the API's signed link, which needs the
    bearer token), or None if it isn't one."""
    match = _CATALOG_COVER.fullmatch(link or "")
    if match is None:
        return None
    query = parse_qs(match.group(2))
    src, sig = query.get("src", [""])[0], query.get("sig", [""])[0]
    if not src or not sig:
        return None
    return f"/media/catalogs/{match.group(1)}/cover?" + urlencode({"src": src, "sig": sig})


def safety_headers() -> dict[str, str]:
    return {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Referrer-Policy": "no-referrer",
        "Vary": "Cookie",
    }


def _error(status: int, detail: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        {"detail": detail}, status_code=status, headers={**safety_headers(), **(headers or {})}
    )


def _api_error(exc: ApiError) -> JSONResponse:
    if isinstance(exc, SignInRequired):
        return _error(401, "sign in first")
    if isinstance(exc, UploadConflict):
        return _error(409, exc.detail, {"Upload-Offset": str(exc.offset)})
    if exc.status == 0:  # the API couldn't be reached: the browser may try again
        return _error(503, exc.detail, {"Retry-After": "2"})
    return _error(exc.status, exc.detail)


def session_api(settings: Settings, request: Request) -> EchoBookApi | None:
    """An API client using this browser session's tokens, or None if it isn't signed in. The
    session is the one in the request's signed cookie, so a browser only ever acts as its own
    user."""
    session_id = request.session.get("id") if "session" in request.scope else None
    if not isinstance(session_id, str):
        return None
    store = MappingTokenStore(app.storage.user, session_key=session_id)
    if store.get() is None:
        return None
    return EchoBookApi(settings.api_url, tokens=store, device_name="web")


async def proxy(
    api: EchoBookApi,
    request: Request,
    path: str,
    *,
    kind: Literal["file", "cover"],
    attachment: bool = False,
) -> Response:
    """Stream the API's answer for `path` to the browser, with safe headers. `api` is closed once
    the answer has been sent (or has failed)."""
    forwarded = {name: request.headers[name] for name in FORWARDED if name in request.headers}
    forwarded["Accept-Encoding"] = "identity"  # bytes as stored, so lengths and ranges hold
    stack = contextlib.AsyncExitStack()
    stack.push_async_callback(api.aclose)
    try:
        upstream: httpx.Response = await stack.enter_async_context(api.download(path, forwarded))
    except ApiError as exc:
        await stack.aclose()
        return _api_error(exc)
    except BaseException:
        await stack.aclose()
        raise
    status = upstream.status_code
    if status == 401:
        await stack.aclose()
        return _error(401, "sign in first")
    if status >= 400 and status != 416:
        await upstream.aread()
        detail = ApiError.from_response(upstream).detail
        await stack.aclose()
        return _error(status, detail)

    media_type = safe_type(upstream.headers.get("content-type", ""))
    headers = safety_headers()
    for name in PASSED_ON:
        if name in upstream.headers:
            headers[name] = upstream.headers[name]
    headers["Cache-Control"] = upstream.headers.get("cache-control", "private, no-cache")
    if "private" not in headers["Cache-Control"]:
        headers["Cache-Control"] = "private, no-cache"
    if kind == "file":
        headers["Content-Disposition"] = disposition(
            filename_of(upstream.headers.get("content-disposition")),
            media_type,
            attachment=attachment,
        )
    elif not media_type.startswith("image/"):
        await stack.aclose()
        return _error(404, "no cover")
    if status in (304, 416):
        await stack.aclose()
        headers.pop("content-length", None)
        return Response(status_code=status, headers=headers)

    async def body() -> AsyncIterator[bytes]:
        try:
            async for part in upstream.aiter_raw():
                yield part
        finally:
            await stack.aclose()

    return StreamingResponse(
        body(),
        status_code=status,
        media_type=media_type,
        headers=headers,
        background=BackgroundTask(stack.aclose),
    )


def register(settings: Settings) -> None:
    def signed_in(request: Request) -> EchoBookApi | JSONResponse:
        api = session_api(settings, request)
        return api if api is not None else _error(401, "sign in first")

    @app.get("/media/books/{book_id}/files/{file_id}", include_in_schema=False)
    async def book_file(
        book_id: uuid.UUID, file_id: uuid.UUID, request: Request, download: bool = False
    ) -> Response:
        api = signed_in(request)
        if isinstance(api, Response):
            return api
        path = f"/books/{book_id}/files/{file_id}"
        return await proxy(api, request, path, kind="file", attachment=download)

    @app.get("/media/books/{book_id}/cover", include_in_schema=False)
    async def book_cover(
        book_id: uuid.UUID,
        request: Request,
        size: Literal["thumbnail", "original"] = "thumbnail",
    ) -> Response:
        api = signed_in(request)
        if isinstance(api, Response):
            return api
        return await proxy(api, request, f"/books/{book_id}/cover?size={size}", kind="cover")

    @app.get("/media/ingest/{item_id}/cover", include_in_schema=False)
    async def item_cover(item_id: uuid.UUID, request: Request) -> Response:
        api = signed_in(request)
        if isinstance(api, Response):
            return api
        return await proxy(api, request, f"/ingest/{item_id}/cover", kind="cover")

    @app.get("/media/catalogs/{slug}/cover", include_in_schema=False)
    async def catalog_cover(
        slug: str,
        request: Request,
        src: str = Query(max_length=2000),
        sig: str = Query(max_length=64),
    ) -> Response:
        """A catalog's cover, through the API's cover route (signed links only, images only)."""
        if not _CATALOG_SLUG.fullmatch(slug):
            return _error(404, "no cover")
        api = signed_in(request)
        if isinstance(api, Response):
            return api
        query = urlencode({"src": src, "sig": sig})
        return await proxy(api, request, f"/catalogs/{slug}/cover?{query}", kind="cover")

    @app.get("/transfer/ingest/{item_id}", include_in_schema=False)
    async def upload_state(item_id: uuid.UUID, request: Request) -> Response:
        """How much of each file has arrived: where to carry on after a break."""
        api = signed_in(request)
        if isinstance(api, Response):
            return api
        async with api:
            try:
                item = await api.ingest_item(item_id)
            except ApiError as exc:
                return _api_error(exc)
        files = [
            {"position": f.position, "size": f.size, "received": f.received} for f in item.files
        ]
        return JSONResponse(
            {"status": item.status, "chunk_bytes": item.chunk_bytes, "files": files},
            headers={**safety_headers(), "Cache-Control": "no-store"},
        )

    @app.put("/transfer/ingest/{item_id}/files/{position}", include_in_schema=False)
    async def upload_chunk(
        item_id: uuid.UUID, position: int, offset: int, request: Request
    ) -> Response:
        """One chunk from the browser, streamed on to the API as it arrives."""
        if request.headers.get(UPLOAD_HEADER) != "1":
            return _error(403, "uploads come only from EchoBook's upload page")
        if offset < 0 or position < 0:
            return _error(422, "offset and position can't be negative")
        api = signed_in(request)
        if isinstance(api, Response):
            return api
        declared = request.headers.get("content-length", "")
        length = int(declared) if declared.isdigit() else None
        async with api:
            try:
                row = await api.put_chunk(item_id, position, offset, request.stream(), length)
            except ApiError as exc:
                return _api_error(exc)
        return JSONResponse(row.model_dump(mode="json"), headers=safety_headers())

    @app.post("/transfer/ingest/{item_id}/complete", include_in_schema=False)
    async def upload_complete(item_id: uuid.UUID, request: Request) -> Response:
        """Say every byte is in. The browser calls this itself once it has sent the last chunk,
        so an upload finishes even if the page's own connection to this server has dropped."""
        if request.headers.get(UPLOAD_HEADER) != "1":
            return _error(403, "uploads come only from EchoBook's upload page")
        api = signed_in(request)
        if isinstance(api, Response):
            return api
        async with api:
            try:
                item = await api.complete_upload(item_id)
            except ApiError as exc:
                return _api_error(exc)
        return JSONResponse(
            {"status": item.status, "job_id": str(item.job_id) if item.job_id else None},
            headers={**safety_headers(), "Cache-Control": "no-store"},
        )
