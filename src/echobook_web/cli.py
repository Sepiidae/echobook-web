"""`echobook-web` command line."""

import logging
import secrets

from nicegui import ui

from .config import Settings
from .ui import register

log = logging.getLogger("echobook_web")

RECONNECT_TIMEOUT = 60.0  # seconds; NiceGUI's default is 3


def storage_secret(settings: Settings) -> str:
    if settings.storage_secret is not None and settings.storage_secret.get_secret_value():
        return settings.storage_secret.get_secret_value()
    log.warning(
        "ECHOBOOK_WEB_STORAGE_SECRET is not set: using a random one, so everyone has to sign in "
        "again after a restart"
    )
    return secrets.token_urlsafe(32)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    settings = Settings()
    register(settings)
    ui.run(
        title="EchoBook",
        host=settings.host,
        port=settings.port,
        storage_secret=storage_secret(settings),
        dark=None,  # follow the browser's light or dark preference
        reload=False,
        show=False,
        # Long uploads keep the browser busy; a page that loses its connection for a while
        # (a laptop lid, a flaky network) keeps its state this long. The browser finishes
        # uploads itself in any case (see static/upload.js).
        reconnect_timeout=RECONNECT_TIMEOUT,
    )


if __name__ in {"__main__", "__mp_main__"}:
    main()
