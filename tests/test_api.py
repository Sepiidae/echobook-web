import httpx

from echobook_web.api import EchoBookApi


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
