from functools import lru_cache

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    APP_ENV: str = "dev"
    SECRET_KEY: SecretStr = SecretStr("change-me")
    DATABASE_URL: str = "sqlite:///./dev.db"
    BASE_URL: str = "http://localhost:8000"
    DISPLAY_TZ: str = "Asia/Manila"
    LOG_FORMAT: str = ""  # json | text; empty = json in prod, text in dev

    MAIL_BACKEND: str = "console"
    SUPPORT_EMAIL: str = "helpdesk@example.com"
    GMAIL_CLIENT_ID: SecretStr = SecretStr("")
    GMAIL_CLIENT_SECRET: SecretStr = SecretStr("")
    GMAIL_REFRESH_TOKEN: SecretStr = SecretStr("")

    CLASSIFIER_BACKEND: str = "keyword"
    ANTHROPIC_API_KEY: SecretStr = SecretStr("")
    CLASSIFIER_MODEL: str = "claude-haiku-5-5"
    CLASSIFIER_CONFIDENCE_THRESHOLD: float = 0.70
    CLASSIFIER_EFFORT: str = "low"  # low | medium | high; sent as output_config.effort

    SCHEDULER_ENABLED: bool = False
    POLL_INTERVAL_SECONDS: int = 60
    ESCALATION_INTERVAL_SECONDS: int = 300
    INTERNAL_TICK_TOKEN: SecretStr = SecretStr("change-me")

    SEED_ADMIN_EMAIL: str = "admin@example.com"
    SEED_DEFAULT_PASSWORD: SecretStr = SecretStr("change-me")
    # One-off: when true, seed also resets the seeded demo accounts to SEED_DEFAULT_PASSWORD.
    SEED_RESET_PASSWORDS: bool = False

    @field_validator("APP_ENV")
    @classmethod
    def _normalize_env(cls, v: str) -> str:
        # "Prod" / "production" must not silently run with dev rules (weak secret, non-secure cookie).
        v = v.strip().lower()
        v = {"production": "prod", "development": "dev"}.get(v, v)
        if v not in ("dev", "prod"):
            raise ValueError("APP_ENV must be 'dev' or 'prod'")
        return v

    @field_validator("CLASSIFIER_EFFORT")
    @classmethod
    def _check_effort(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("low", "medium", "high"):
            raise ValueError("CLASSIFIER_EFFORT must be low, medium or high")
        return v

    @field_validator("DATABASE_URL")
    @classmethod
    def _normalize_db_url(cls, v: str) -> str:
        # Neon/Heroku style URLs have no driver; we ship psycopg 3.
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                return "postgresql+psycopg://" + v[len(prefix):]
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
