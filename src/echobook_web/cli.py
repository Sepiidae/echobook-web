"""`echobook-web` command line."""

from nicegui import ui

from .config import Settings
from .ui import register


def main() -> None:
    settings = Settings()
    register(settings)
    ui.run(
        title="EchoBook",
        host=settings.host,
        port=settings.port,
        storage_secret=settings.storage_secret,
        reload=False,
        show=False,
    )


if __name__ in {"__main__", "__mp_main__"}:
    main()
