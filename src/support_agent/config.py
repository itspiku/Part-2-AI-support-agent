"""Settings, read from the environment or a local .env file."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="AGENT_", extra="ignore")

    # The app connects as a role that owns nothing, so row-level security always applies to it.
    database_url: str = "postgresql://support_app@127.0.0.1:5432/postgres"

    # Shared with the store app (Part 1), which signs customer and staff sessions.
    jwt_secret: SecretStr = SecretStr("dev-only-secret-change-me-dev-only-secret")
    store_api_url: str = "http://127.0.0.1:8000/standin"
    store_api_token: SecretStr = SecretStr("dev-only-store-token")

    llm_mode: Literal["claude", "offline"] = "offline"
    model: str = "claude-opus-5-6"
    effort: Literal["low", "medium", "high"] = "medium"

    embedder: Literal["local", "hash"] = "local"

    payment_mode: Literal["simulated", "stripe"] = "simulated"
    stripe_secret_key: SecretStr | None = None
    stripe_webhook_secret: SecretStr | None = None

    demo_mode: bool = False

    max_steps_per_turn: int = Field(default=8, ge=1, le=20)
    max_customer_messages: int = Field(default=40, ge=1)
    max_messages_per_minute: int = Field(default=10, ge=1)

    @model_validator(mode="after")
    def refuse_unsafe_combinations(self) -> "Settings":
        if not self.demo_mode:
            for name in ("jwt_secret", "store_api_token"):
                if getattr(self, name).get_secret_value().startswith("dev-only"):
                    raise ValueError(f"AGENT_{name.upper()} must be set outside demo mode")
        if self.payment_mode == "stripe":
            key = self.stripe_secret_key.get_secret_value() if self.stripe_secret_key else ""
            # This project only ever runs against Stripe's test mode.
            if not key.startswith(("sk_test_", "rk_test_")):
                raise ValueError("AGENT_STRIPE_SECRET_KEY must be a Stripe test-mode key")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
