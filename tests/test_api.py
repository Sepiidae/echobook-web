import httpx
import pytest

from echobook_web.api import ApiError, EchoBookApi, SignInRequired
from echobook_web.shell import device_name, safe_next


def meta(min_api: int, max_api: int, min_web: str = "0.0.1") -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/meta"
        return httpx.Response(
            200,
            json={
                "version": "1.2.3",
                "api": {"min": min_api, "max": max_api},
                "min_client": {"web": min_web, "desktop": "0.1.0", "mobile": "0.1.0"},
            },
        )

    return httpx.MockTransport(handler)


async def test_compatible_server() -> None:
    api = EchoBookApi("http://server", transport=meta(1, 1))
    info = await api.server_info()
    assert info.version == "1.2.3" and info.compatible
    await api.aclose()


async def test_server_that_dropped_v1_is_incompatible() -> None:
    api = EchoBookApi("http://server", transport=meta(2, 3))
    assert not (await api.server_info()).compatible
    await api.aclose()


async def test_server_requiring_newer_web_is_incompatible() -> None:
    api = EchoBookApi("http://server", transport=meta(1, 1, min_web="99.0.0"))
    assert not (await api.server_info()).compatible
    await api.aclose()


def test_error_messages_are_readable() -> None:
    locked = httpx.Response(
        429, json={"detail": "too many attempts"}, headers={"Retry-After": "300"}
    )
    error = ApiError.from_response(locked)
    assert error.status == 429 and error.retry_after == 300
    assert error.message == "Too many attempts. Try again in 5 minutes."
    invalid = httpx.Response(
        422, json={"detail": [{"loc": ["body", "name"], "msg": "String too long"}]}
    )
    assert ApiError.from_response(invalid).detail == "name: String too long"
    assert ApiError.from_response(httpx.Response(502, text="<html>")).detail == "Bad Gateway"


def test_sign_in_redirects_stay_on_this_site() -> None:
    assert safe_next("/repos/1?x=2") == "/repos/1?x=2"
    for target in ("https://evil.example", "//evil.example", "/\\evil.example", "", None):
        assert safe_next(target) == "/"


def test_device_names() -> None:
    firefox_mac = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14.5; rv:128.0) Gecko/20100101 Firefox/128.0"
    )
    assert device_name(firefox_mac) == "Firefox on macOS (web)"
    assert device_name("") == "Browser (web)"


async def test_unreachable_server_is_an_api_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    api = EchoBookApi("http://server", transport=httpx.MockTransport(refuse))
    with pytest.raises(ApiError) as exc:
        await api.needs_setup()
    assert exc.value.status == 0 and "reach" in exc.value.detail
    with pytest.raises(SignInRequired):  # no session: nothing is sent
        await api.me()
    await api.aclose()
