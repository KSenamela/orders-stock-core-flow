"""Settings, read from environment variables or from a .env file in the working directory."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    worker_enabled: bool = True
    worker_poll_interval_seconds: float = Field(default=1.0, gt=0)
    db_pool_max_size: int = Field(default=10, ge=2)
    log_level: str = "INFO"
