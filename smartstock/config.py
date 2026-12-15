from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str = "sqlite:///./smartstock.db"
    jwt_secret: str = Field(
        default="development-only-secret-change-before-deployment",
        min_length=32,
    )
    bootstrap_token: str = ""
    access_token_minutes: int = Field(default=30, gt=0)

    model_config = SettingsConfigDict(
        env_prefix="SMARTSTOCK_",
        env_file=".env",
        extra="ignore",
    )


settings = Settings()
