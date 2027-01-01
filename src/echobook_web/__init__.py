"""EchoBook web client."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("echobook-web")
except PackageNotFoundError:
    __version__ = "0.0.0"
