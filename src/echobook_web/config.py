"""Web client settings (ECHOBOOK_WEB_* environment variables)."""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ECHOBOOK_WEB_", env_file=".env", extra="ignore")

    # The web client talks to the server only through its REST API, never to the database.
    api_url: str = "http://127.0.0.1:8080"
    host: str = "127.0.0.1"
    port: int = 8081
    # Signs the browser's session cookie, which only holds a random id: the API tokens stay in
    # this server's per-user storage. Set ECHOBOOK_WEB_STORAGE_SECRET (32+ random characters) so
    # sessions survive restarts and are shared by every replica; if unset, a random secret is
    # made at startup and everyone has to sign in again after a restart.
    storage_secret: SecretStr | None = None
