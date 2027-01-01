"""Web client settings (ECHOBOOK_WEB_* environment variables)."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ECHOBOOK_WEB_", env_file=".env", extra="ignore")

    # The web client talks to the server only through its REST API, never to the database.
    api_url: str = "http://127.0.0.1:8080"
    host: str = "127.0.0.1"
    port: int = 8081
    storage_secret: str = "change-me"  # signs the browser session cookie
