from functools import lru_cache
from pathlib import Path
from typing import Annotated
from urllib.parse import quote_plus

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "MOSAIC API"
    environment: str = "development"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"
    db_user: str = "mosaic"
    db_password: str = "mosaic"
    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "mosaic"
    database_url: str | None = None
    secret_key: str = "development-only-change-me-use-a-longer-local-secret-key"
    access_token_expire_minutes: int = 30
    storage_root: str = ".mosaic-storage"
    max_upload_size_bytes: int = 25_000_000
    report_export_max_rows: int = 50_000
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout_seconds: int = 30
    backend_cors_origins: Annotated[list[str], NoDecode] = ["http://localhost:5173"]
    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_redirect_uri: str = "http://localhost:8000/api/v1/auth/google/callback"
    frontend_url: str = "http://localhost:5173"
    backend_url: str = "http://localhost:8000"
    email_verification_expire_minutes: int = 30
    password_reset_expire_minutes: int = 30
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from_email: str = "no-reply@mosaic.local"
    smtp_use_tls: bool = True
    import_stale_after_minutes: int = 60
    auth_rate_limit_attempts: int = 10
    auth_rate_limit_ip_attempts: int = 100
    auth_rate_limit_window_seconds: int = 60

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[3] / ".env",
        case_sensitive=False,
        extra="ignore",
    )

    @field_validator("backend_cors_origins", mode="before")
    @classmethod
    def parse_origins(cls, value: str | list[str]) -> list[str]:
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @model_validator(mode="after")
    def build_database_url(self) -> "Settings":
        if self.access_token_expire_minutes < 1:
            raise ValueError("access_token_expire_minutes must be positive")
        if (
            self.email_verification_expire_minutes < 1
            or self.password_reset_expire_minutes < 1
            or self.smtp_port < 1
        ):
            raise ValueError("email verification and SMTP settings are invalid")
        if self.max_upload_size_bytes < 1 or self.report_export_max_rows < 1:
            raise ValueError("upload and report export limits must be positive")
        if self.import_stale_after_minutes < 1:
            raise ValueError("import_stale_after_minutes must be positive")
        if (
            self.auth_rate_limit_attempts < 1
            or self.auth_rate_limit_ip_attempts < 1
            or self.auth_rate_limit_window_seconds < 1
        ):
            raise ValueError("authentication rate limit settings are invalid")
        if self.db_pool_size < 1 or self.db_max_overflow < 0 or self.db_pool_timeout_seconds < 1:
            raise ValueError("database pool settings are invalid")
        if self.environment.lower() in {"production", "prod"}:
            if self.debug:
                raise ValueError("debug must be disabled in production")
            if len(self.secret_key) < 32 or self.secret_key.startswith("development-only"):
                raise ValueError("a strong production secret_key is required")
            if self.db_password == "mosaic" or self.db_password.strip() == "":
                raise ValueError("a production database password is required")
            if self.database_url is not None and self.database_url.startswith("sqlite"):
                raise ValueError("SQLite is not supported in production")
            if not self.backend_cors_origins or any(
                origin == "*" or "localhost" in origin or "127.0.0.1" in origin
                for origin in self.backend_cors_origins
            ):
                raise ValueError("production CORS origins must be explicit deployed origins")
        if self.database_url is None or not self.database_url.strip():
            encoded_password = quote_plus(self.db_password)
            self.database_url = (
                f"postgresql+psycopg://{self.db_user}:{encoded_password}"
                f"@{self.db_host}:{self.db_port}/{self.db_name}"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
