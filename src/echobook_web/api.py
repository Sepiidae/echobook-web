"""Thin client for the EchoBook REST API.

Bindings for the full API will be generated from the server's OpenAPI document
(`echobook-server/openapi/v1.json`); this module holds what the shell of the app needs.
"""

from dataclasses import dataclass

import httpx

from . import __version__

SUPPORTED_API = 1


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


class EchoBookApi:
    def __init__(self, base_url: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(base_url=base_url, timeout=10.0, transport=transport)

    async def server_info(self) -> ServerInfo:
        response = await self._client.get("/api/v1/meta")
        response.raise_for_status()
        body = response.json()
        return ServerInfo(
            version=body["version"],
            api_min=body["api"]["min"],
            api_max=body["api"]["max"],
            min_web=body["min_client"]["web"],
        )

    async def aclose(self) -> None:
        await self._client.aclose()
