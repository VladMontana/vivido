from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    bot_token: SecretStr = SecretStr("")
    redis_url: str = "redis://localhost:6379/0"
    lux_fallback_enabled: bool = False
    bot_admin_ids: set[int] = Field(default_factory=set)
    sglypa_beta_chat_ids: set[int] = Field(default_factory=set)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


def get_settings() -> Settings:
    return Settings()
