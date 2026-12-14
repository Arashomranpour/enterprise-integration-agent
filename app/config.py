"""Application settings, read from the environment (and a local, gitignored .env)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote_plus

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "local"
    log_level: str = "INFO"

    # --- Storage -------------------------------------------------------------------------------
    # Application data (workflow runs, approvals, audit trail).
    database_url: str = "sqlite+aiosqlite:///./eia.db"
    # Data of the *mock* CRM / ERP / ticketing / email systems. Defaults to database_url.
    mock_database_url: str | None = None
    # LangGraph checkpoints. "memory", "sqlite:///path" or a postgresql:// URL. Defaults from database_url.
    checkpoint_url: str | None = None

    # --- Integrations: which adapter backs each system --------------------------------------
    # Built-in names: mock | mcp | mcp_local | hubspot (crm only), or "package.module:ClassName" for your own.
    # mcp_local runs the mock systems' MCP servers inside this process (serverless: no extra services).
    crm_adapter: str = "mock"
    erp_adapter: str = "mock"
    ticketing_adapter: str = "mock"
    email_adapter: str = "mock"
    crm_mcp_url: str = "http://localhost:8101/mcp"
    erp_mcp_url: str = "http://localhost:8102/mcp"
    ticketing_mcp_url: str = "http://localhost:8103/mcp"
    hubspot_access_token: SecretStr | None = None
    hubspot_base_url: str = "https://api.hubapi.com"
    integration_timeout_s: float = 10.0
    integration_max_attempts: int = 3

    # --- Background jobs -----------------------------------------------------------------------
    queue_backend: Literal["inline", "redis", "sqs"] = "inline"
    redis_url: str = "redis://localhost:6379/0"
    sqs_queue_url: str | None = None
    aws_region: str = "eu-west-1"
    job_max_attempts: int = 3
    # Serverless (Lambda): nothing may run after the response is sent, so the API runs each job
    # inside the request that created it instead of in a background task.
    run_jobs_in_request: bool = False

    # --- LLM -------------------------------------------------------------------------------------
    # heuristic: deterministic rules, no model calls. groq: Groq-hosted model.
    llm_provider: Literal["heuristic", "groq"] = "heuristic"
    # server: workers use GROQ_API_KEY (internal deployments, CLI, evals).
    # byok:   each caller sends X-Groq-Api-Key; the key lives in memory for that request only.
    llm_key_mode: Literal["server", "byok"] = "server"
    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-120b"

    # --- Auth ------------------------------------------------------------------------------------
    # JSON object: {"<api key>": {"user_id": "...", "role": "..."}}. Use a real IdP (OIDC/JWT) in production.
    api_keys_json: str = Field(default="{}", alias="API_KEYS")

    policy_file: str = str(Path(__file__).resolve().parent.parent / "policies" / "policies.yaml")

    # On AWS the database password comes from the RDS-managed secret, so the URL is assembled here.
    db_host: str | None = None
    db_port: int = 5432
    db_name: str = "eia"
    db_user: str | None = None
    db_password: SecretStr | None = None
    # Amazon RDS / Aurora IAM authentication: no password, a signed token per connection (AWS_REGION).
    db_iam_auth: bool = False

    @property
    def db_iam_region(self) -> str | None:
        return self.aws_region if self.db_iam_auth else None

    @model_validator(mode="after")
    def _assemble_database_url(self) -> Settings:
        if self.db_host and self.db_user and self.db_password:
            pw = quote_plus(self.db_password.get_secret_value())
            self.database_url = f"postgresql+psycopg://{self.db_user}:{pw}@{self.db_host}:{self.db_port}/{self.db_name}"
        # Hosted Postgres (Neon, Supabase, ...) hands out postgresql:// URLs; SQLAlchemy needs the driver.
        self.database_url = _with_psycopg(self.database_url)
        if self.mock_database_url:
            self.mock_database_url = _with_psycopg(self.mock_database_url)
        return self

    @property
    def api_keys(self) -> dict[str, dict[str, str]]:
        return json.loads(self.api_keys_json or "{}")

    @property
    def effective_mock_database_url(self) -> str:
        return self.mock_database_url or self.database_url

    @property
    def effective_checkpoint_url(self) -> str:
        if self.checkpoint_url:
            return self.checkpoint_url
        if self.database_url.startswith("postgresql"):
            return self.database_url.replace("+psycopg", "").replace("+asyncpg", "")
        return "sqlite:///./checkpoints.db"


def _with_psycopg(url: str) -> str:
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url.removeprefix(prefix)
    return url


@lru_cache
def get_settings() -> Settings:
    return Settings()
