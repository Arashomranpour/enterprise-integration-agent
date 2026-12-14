"""Policy engine, heuristic triage, permissions, HubSpot mapping, adapter registry."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.adapters.base import Customer, NotFoundError, Order, OrderItem, TransientError
from app.adapters.hubspot import HubSpotCRMAdapter
from app.adapters.registry import build_adapters
from app.agent.llm import HeuristicReasoner
from app.agent.policy import load_policy
from app.config import Settings
from app.permissions import PermissionDenied, Principal, check_can_approve, required_approval_role

NOW = datetime(2026, 12, 14, tzinfo=UTC)


def customer(tier="standard", **kw):
    return Customer(id="C1", name="Test User", email="t@example.com", tier=tier, **kw)


def order(delivered_days_ago=5, status="delivered", total=100.0, placed_days_ago=None, refunded=0.0):
    placed = NOW - timedelta(days=placed_days_ago if placed_days_ago is not None else delivered_days_ago + 3)
    return Order(
        id="ORD-1",
        customer_id="C1",
        status=status,
        placed_at=placed,
        delivered_at=NOW - timedelta(days=delivered_days_ago) if status == "delivered" else None,
        items=[OrderItem(sku="S1", name="Thing", quantity=1, unit_price=total)],
        total=total,
        refunded_amount=refunded,
    )


@pytest.fixture(scope="module")
def policy():
    return load_policy(Settings(_env_file=None).policy_file)


def test_policy_replacement_first_when_in_stock(policy):
    d = policy.evaluate("damaged", customer(), order(), {"S1": 5}, now=NOW)
    assert [o.action for o in d.options] == ["replacement", "refund"]


def test_policy_window_by_tier(policy):
    assert policy.evaluate("damaged", customer("standard"), order(40), {"S1": 1}, now=NOW).requires_escalation
    gold = policy.evaluate("damaged", customer("gold"), order(40), {"S1": 1}, now=NOW)
    assert not gold.requires_escalation and gold.options[0].action == "replacement"
    plat = policy.evaluate("damaged", customer("platinum"), order(70), {"S1": 1}, now=NOW)
    assert plat.options[0].action == "goodwill_credit" and plat.options[0].amount == 10.0


def test_policy_refund_never_exceeds_balance(policy):
    d = policy.evaluate("quality", customer(), order(total=100, refunded=30), {}, now=NOW)
    assert d.options[0].amount == 70.0
    assert policy.evaluate("quality", customer(), order(refunded=100), {}, now=NOW).requires_escalation


def test_policy_late_delivery(policy):
    shipped = order(status="shipped", placed_days_ago=15)
    d = policy.evaluate("late_delivery", customer("gold"), shipped, {}, now=NOW)
    assert d.options[0].action == "partial_refund" and d.options[0].amount == 15.0
    early = order(status="shipped", placed_days_ago=4)
    assert policy.evaluate("late_delivery", customer(), early, {}, now=NOW).requires_escalation


@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("The vase arrived shattered", "damaged"),
        ("You sent me the wrong colour", "wrong_item"),
        ("The toaster stopped working after a day", "defective"),
        ("My package still hasn't arrived", "late_delivery"),
        ("I was charged twice", "billing"),
        ("One part is missing from the box", "missing_item"),
        ("I love chocolate and my plate is fine, just a question", "other"),  # no false 'late' match
    ],
)
async def test_heuristic_triage(text, category):
    t = await HeuristicReasoner().triage("Help", text + " for order ord-77")
    assert t.category == category and t.order_id == "ORD-77"


def test_approval_limits():
    assert required_approval_role(50) == "support_agent"
    assert required_approval_role(500) == "supervisor"
    assert required_approval_role(5000) == "finance_manager"
    check_can_approve(Principal.human("u", "supervisor"), 999)
    with pytest.raises(PermissionDenied):
        check_can_approve(Principal.human("u", "support_agent"), 101)
    with pytest.raises(PermissionDenied):
        check_can_approve(Principal.human("u", "auditor"), 1)


def _hubspot(handler) -> HubSpotCRMAdapter:
    return HubSpotCRMAdapter("test-token", transport=httpx.MockTransport(handler))


async def test_hubspot_maps_contact_to_customer():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "901",
                        "properties": {
                            "firstname": "Ada",
                            "lastname": "King",
                            "email": "ada@example.com",
                            "customer_tier": "Platinum",
                            "total_revenue": "1234.5",
                            "createdate": "2020-01-02T03:04:05Z",
                        },
                    }
                ]
            },
        )

    c = await _hubspot(handler).find_customer_by_email("ada@example.com")
    assert (c.id, c.name, c.tier, c.lifetime_value) == ("901", "Ada King", "platinum", 1234.5)
    assert seen["auth"] == "Bearer test-token"
    assert seen["body"]["filterGroups"][0]["filters"][0]["value"] == "ada@example.com"


async def test_hubspot_errors_map_to_neutral_errors():
    with pytest.raises(NotFoundError):
        await _hubspot(lambda r: httpx.Response(200, json={"results": []})).find_customer_by_email("x@y.z")
    with pytest.raises(TransientError):
        await _hubspot(lambda r: httpx.Response(429)).get_customer("1")
    with pytest.raises(NotFoundError):
        await _hubspot(lambda r: httpx.Response(404)).get_customer("1")


async def test_hubspot_note_association():
    def handler(request):
        body = json.loads(request.content)
        assert request.url.path == "/crm/v3/objects/notes"
        assert body["associations"][0]["to"]["id"] == "901"
        return httpx.Response(201, json={"id": "n-1"})

    r = await _hubspot(handler).log_interaction("901", "Resolved complaint")
    assert r.interaction_id == "n-1"


def test_registry_builds_configured_adapters(tmp_path):
    s = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path.as_posix()}/a.db",
        crm_adapter="hubspot",
        hubspot_access_token="test-token",
        erp_adapter="mcp",
    )
    a = build_adapters(s)
    assert a.describe() == {
        "crm": "HubSpotCRMAdapter",
        "erp": "McpERPAdapter",
        "ticketing": "MockTicketingAdapter",
        "email": "MockEmailAdapter",
    }


def test_registry_loads_custom_class(tmp_path):
    s = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path.as_posix()}/a.db",
        crm_adapter="tests.test_units:StubCRM",
    )
    assert build_adapters(s).describe()["crm"] == "StubCRM"


class StubCRM:
    """What a customer's own adapter looks like: any class with the CRMAdapter methods."""

    system = "crm"

    def __init__(self, settings):
        self.settings = settings

    async def get_customer(self, customer_id): ...

    async def find_customer_by_email(self, email): ...

    async def log_interaction(self, customer_id, summary): ...


def test_hosted_postgres_url_gets_driver():
    from app.config import Settings

    s = Settings(_env_file=None, database_url="postgresql://u:p@ep-x.neon.tech/neondb?sslmode=require")
    assert s.database_url == "postgresql+psycopg://u:p@ep-x.neon.tech/neondb?sslmode=require"
    assert s.effective_checkpoint_url == "postgresql://u:p@ep-x.neon.tech/neondb?sslmode=require"


async def test_mcp_local_adapters_round_trip(tmp_path):
    from app.adapters.registry import build_adapters
    from app.config import Settings

    s = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'm.db'}",
        crm_adapter="mcp_local",
        erp_adapter="mcp_local",
        ticketing_adapter="mcp_local",
        email_adapter="mcp_local",
    )
    a = build_adapters(s)
    assert a.describe()["crm"] == "McpCRMAdapter"
    assert (await a.crm.find_customer_by_email("maria.lopez@example.com")).id == "CUST-1001"
    assert (await a.erp.get_order("ORD-5001")).customer_id == "CUST-1001"


async def test_inline_queue_in_request_runs_before_returning():
    from app.jobs.queue import InlineQueue, Job

    done: list[str] = []

    async def handler(job: Job) -> None:
        done.append(job.run_id)

    q = InlineQueue(in_request=True)
    q.bind(handler)
    await q.enqueue(Job("start_workflow", "run-1"))
    assert done == ["run-1"]


def test_iam_auth_signs_a_token_per_connection(monkeypatch):
    from sqlalchemy.ext.asyncio import create_async_engine

    from app import db_auth

    calls: list[tuple] = []
    monkeypatch.setattr(db_auth, "iam_token", lambda *a: calls.append(a) or f"token-{len(calls)}")
    url = "postgresql+psycopg://eia_app@db.example.com:5432/eia"
    engine = create_async_engine(url)
    db_auth.use_iam_auth(engine, url, "us-east-1")
    params: dict = {}
    engine.sync_engine.dialect.dispatch.do_connect(engine.sync_engine.dialect, None, [], params)
    assert params == {"password": "token-1", "sslmode": "require"}
    assert calls == [("db.example.com", 5432, "eia_app", "us-east-1")]
