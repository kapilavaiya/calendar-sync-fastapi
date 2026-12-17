from cryptography.fernet import Fernet
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str

    @field_validator("database_url")
    @classmethod
    def postgres_only(cls, value: str) -> str:
        url = value.replace("postgresql://", "postgresql+psycopg://", 1)
        if not url.startswith("postgresql+psycopg://"):
            raise ValueError("Use a PostgreSQL URL with the psycopg driver")
        return url


class Settings(DatabaseSettings):
    google_client_id: str = ""
    google_client_secret: SecretStr = SecretStr("")
    google_redirect_uri: str = "http://localhost:8000/auth/google/callback"
    token_encryption_key: SecretStr
    sync_interval_seconds: int = Field(default=30, ge=1)

    @property
    def google_configured(self) -> bool:
        return bool(
            self.google_client_id.strip() and self.google_client_secret.get_secret_value().strip()
        )

    @field_validator("token_encryption_key")
    @classmethod
    def valid_key(cls, value: SecretStr) -> SecretStr:
        Fernet(value.get_secret_value().encode())
        return value
