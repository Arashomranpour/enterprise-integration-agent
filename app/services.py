"""Wires settings -> database, adapters, gateway, policy, engine, queue. Shared by the API and the worker."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass

from app.adapters.registry import Adapters, build_adapters
from app.agent.engine import WorkflowEngine, open_checkpointer
from app.agent.gateway import ToolGateway
from app.agent.llm import Reasoner, make_reasoner
from app.agent.policy import load_policy
from app.audit import AuditLog
from app.config import Settings
from app.db import Database
from app.jobs.queue import JobQueue, build_queue
from app.runs import RunStore


@dataclass
class Services:
    settings: Settings
    db: Database
    adapters: Adapters
    audit: AuditLog
    runs: RunStore
    engine: WorkflowEngine
    queue: JobQueue

    def server_reasoner(self) -> Reasoner:
        """Model used by background workers. In BYOK mode workers never hold a key."""
        s = self.settings
        key = s.groq_api_key.get_secret_value() if (s.groq_api_key and s.llm_key_mode == "server") else None
        return make_reasoner(s.llm_provider, key, s.groq_model)


@contextlib.asynccontextmanager
async def build_services(
    settings: Settings, *, adapters: Adapters | None = None, queue: JobQueue | None = None
) -> AsyncIterator[Services]:
    db = Database(settings.database_url, settings.db_iam_region)
    await db.create_all()
    audit, runs = AuditLog(db), RunStore(db)
    adapters = adapters or build_adapters(settings)
    gateway = ToolGateway(
        adapters, audit, timeout_s=settings.integration_timeout_s, max_attempts=settings.integration_max_attempts
    )
    async with open_checkpointer(settings.effective_checkpoint_url, settings.db_iam_region) as checkpointer:
        engine = WorkflowEngine(checkpointer, gateway, load_policy(settings.policy_file), audit, runs)
        q = queue or build_queue(settings)
        services = Services(settings, db, adapters, audit, runs, engine, q)
        try:
            yield services
        finally:
            await q.close()
            await db.dispose()
