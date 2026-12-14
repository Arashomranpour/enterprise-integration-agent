"""IAM database authentication for Amazon RDS / Aurora.

With DB_IAM_AUTH=true the database URL carries no password: each new connection signs a short-lived
token with the process's AWS credentials (the Lambda role). Nothing secret is stored anywhere.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine


@lru_cache
def _rds_client(region: str) -> Any:
    import boto3

    return boto3.client("rds", region_name=region)


def iam_token(host: str, port: int, user: str, region: str) -> str:
    """Signed locally, valid 15 minutes: no network call."""
    return _rds_client(region).generate_db_auth_token(DBHostname=host, Port=port, DBUsername=user, Region=region)


def use_iam_auth(engine: AsyncEngine, url: str, region: str) -> None:
    """Give every new connection of this engine a fresh token as its password."""
    parts = urlsplit(url)
    host, port, user = parts.hostname or "", parts.port or 5432, parts.username or ""

    @event.listens_for(engine.sync_engine, "do_connect")
    def _token(dialect: Any, conn_rec: Any, cargs: Any, cparams: dict[str, Any]) -> None:
        cparams["password"] = iam_token(host, port, user, region)
        cparams.setdefault("sslmode", "require")


def iam_connection_class(url: str, region: str) -> type:
    """psycopg connection class for psycopg_pool that signs a token per connection."""
    from psycopg import AsyncConnection

    parts = urlsplit(url)
    host, port, user = parts.hostname or "", parts.port or 5432, parts.username or ""

    class IamAsyncConnection(AsyncConnection):
        @classmethod
        async def connect(cls, conninfo: str = "", **kwargs: Any):  # type: ignore[override]
            kwargs["password"] = iam_token(host, port, user, region)
            kwargs.setdefault("sslmode", "require")
            return await super().connect(conninfo, **kwargs)

    return IamAsyncConnection
