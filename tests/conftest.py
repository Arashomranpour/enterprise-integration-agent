from __future__ import annotations

import json

import pytest

from app.adapters.mock.adapters import MockCRMAdapter, MockEmailAdapter, MockERPAdapter, MockTicketingAdapter
from app.adapters.mock.store import MockStore
from app.adapters.registry import Adapters
from app.config import Settings
from app.jobs.handlers import handle_job, mark_failed
from app.jobs.queue import InlineQueue
from app.services import build_services

API_KEYS = {
    "k-intake": {"user_id": "web-form", "role": "intake"},
    "k-agent": {"user_id": "sam.support", "role": "support_agent"},
    "k-agent2": {"user_id": "kim.support", "role": "support_agent"},
    "k-super": {"user_id": "pat.supervisor", "role": "supervisor"},
    "k-finance": {"user_id": "fran.finance", "role": "finance_manager"},
    "k-audit": {"user_id": "alex.audit", "role": "auditor"},
    "k-admin": {"user_id": "root", "role": "admin"},
}


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path.as_posix()}/app.db",
        mock_database_url=f"sqlite+aiosqlite:///{tmp_path.as_posix()}/mock.db",
        checkpoint_url="memory",
        queue_backend="inline",
        llm_provider="heuristic",
        API_KEYS=json.dumps(API_KEYS),
    )


@pytest.fixture
def store(settings) -> MockStore:
    return MockStore(settings.effective_mock_database_url)


@pytest.fixture
def adapters(store) -> Adapters:
    return Adapters(
        crm=MockCRMAdapter(store),
        erp=MockERPAdapter(store),
        ticketing=MockTicketingAdapter(store),
        email=MockEmailAdapter(store),
    )


@pytest.fixture
async def services(settings, adapters):
    queue = InlineQueue(max_attempts=3, backoff_s=0.01)
    async with build_services(settings, adapters=adapters, queue=queue) as svc:
        svc.engine.gateway.backoff_s = 0.01
        queue.bind(lambda job: handle_job(svc, job), on_dead=lambda job, err: mark_failed(svc, job, err))
        yield svc
        await store_dispose(adapters)


async def store_dispose(adapters: Adapters) -> None:
    store = getattr(adapters.crm, "store", None)
    if store is not None:
        await store.engine.dispose()
