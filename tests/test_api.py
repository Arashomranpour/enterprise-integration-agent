from __future__ import annotations

import contextlib

import httpx
import pytest

from app.api.main import create_app

COMPLAINT = {
    "customer_email": "maria.lopez@example.com",
    "subject": "Blender arrived broken",
    "body": "My order ORD-5001 arrived with a cracked jug. Please help.",
}


@pytest.fixture
async def client(settings, services):
    @contextlib.asynccontextmanager
    async def factory():
        yield services

    app = create_app(settings, services_factory=factory)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            c.svc = services
            yield c


def h(key: str) -> dict:
    return {"X-API-Key": key}


async def submit_and_wait(client, key="k-intake", body=COMPLAINT) -> str:
    r = await client.post("/v1/complaints", json=body, headers=h(key))
    assert r.status_code == 202, r.text
    await client.svc.queue.drain()
    return r.json()["run_id"]


async def test_auth_required(client):
    assert (await client.post("/v1/complaints", json=COMPLAINT)).status_code == 401
    assert (await client.post("/v1/complaints", json=COMPLAINT, headers=h("bad"))).status_code == 401
    assert (await client.get("/v1/approvals", headers=h("k-intake"))).status_code == 403  # intake can't read
    assert (await client.post("/v1/complaints", json=COMPLAINT, headers=h("k-audit"))).status_code == 403


async def test_validation(client):
    bad = {**COMPLAINT, "customer_email": "not-an-email"}
    assert (await client.post("/v1/complaints", json=bad, headers=h("k-intake"))).status_code == 422


async def test_full_flow_over_http(client):
    run_id = await submit_and_wait(client)
    wf = (await client.get(f"/v1/workflows/{run_id}", headers=h("k-agent"))).json()
    assert wf["status"] == "awaiting_approval" and wf["waiting_for_human"]
    assert wf["state"]["proposal"]["action"] == "replacement"

    approvals = (await client.get("/v1/approvals", headers=h("k-agent"))).json()
    assert len(approvals) == 1
    apr = approvals[0]
    assert apr["required_role"] == "supervisor"

    # Support agent's limit is $100: denied, and the denial is audited.
    r = await client.post(f"/v1/approvals/{apr['approval_id']}/decision", json={"approved": True}, headers=h("k-agent"))
    assert r.status_code == 403 and "supervisor" in r.json()["detail"]

    r = await client.post(
        f"/v1/approvals/{apr['approval_id']}/decision", json={"approved": True, "comment": "ok"}, headers=h("k-super")
    )
    assert r.status_code == 202
    await client.svc.queue.drain()

    wf = (await client.get(f"/v1/workflows/{run_id}", headers=h("k-agent"))).json()
    assert wf["status"] == "completed" and wf["state"]["outcome"] == "resolved"

    # Second decision on the same approval is refused.
    r = await client.post(
        f"/v1/approvals/{apr['approval_id']}/decision", json={"approved": False}, headers=h("k-super")
    )
    assert r.status_code == 409

    audit = (await client.get(f"/v1/workflows/{run_id}/audit", headers=h("k-audit"))).json()
    assert audit["integrity"]["valid"]
    types = [e["type"] for e in audit["events"]]
    assert types[0] == "complaint.received"
    assert "approval.denied" in types and "approval.decided" in types and types[-1] == "workflow.completed"
    decided = next(e for e in audit["events"] if e["type"] == "approval.decided")
    assert decided["actor"] == "pat.supervisor"


async def test_support_agent_can_approve_small_refund(client):
    run_id = await submit_and_wait(
        client,
        body={
            "customer_email": "james.chen@example.com",
            "subject": "Wrong size",
            "body": "You sent me the wrong size for ORD-5002.",
        },
    )
    apr = (await client.get("/v1/approvals", headers=h("k-agent"))).json()[0]
    assert apr["amount"] == 89.0 and apr["required_role"] == "support_agent"
    r = await client.post(f"/v1/approvals/{apr['approval_id']}/decision", json={"approved": True}, headers=h("k-agent"))
    assert r.status_code == 202
    await client.svc.queue.drain()
    assert (await client.get(f"/v1/workflows/{run_id}", headers=h("k-agent"))).json()["status"] == "completed"


async def test_separation_of_duties(client):
    await submit_and_wait(
        client,
        key="k-agent",
        body={
            "customer_email": "james.chen@example.com",
            "subject": "Wrong size",
            "body": "You sent me the wrong size for ORD-5002.",
        },
    )
    apr = (await client.get("/v1/approvals", headers=h("k-agent"))).json()[0]
    r = await client.post(f"/v1/approvals/{apr['approval_id']}/decision", json={"approved": True}, headers=h("k-agent"))
    assert r.status_code == 403 and "separation of duties" in r.json()["detail"]
    r = await client.post(
        f"/v1/approvals/{apr['approval_id']}/decision", json={"approved": True}, headers=h("k-agent2")
    )
    assert r.status_code == 202


async def test_bad_option_index(client):
    await submit_and_wait(client)
    apr = (await client.get("/v1/approvals", headers=h("k-super"))).json()[0]
    r = await client.post(
        f"/v1/approvals/{apr['approval_id']}/decision", json={"approved": True, "option_index": 9}, headers=h("k-super")
    )
    assert r.status_code == 422


async def test_reject_needs_no_limit(client):
    run_id = await submit_and_wait(client)
    apr = (await client.get("/v1/approvals", headers=h("k-agent"))).json()[0]
    r = await client.post(
        f"/v1/approvals/{apr['approval_id']}/decision",
        json={"approved": False, "comment": "check photos first"},
        headers=h("k-agent"),
    )
    assert r.status_code == 202
    await client.svc.queue.drain()
    assert (await client.get(f"/v1/workflows/{run_id}", headers=h("k-agent"))).json()["status"] == "rejected"


async def test_byok_mode_requires_key(settings, services, monkeypatch):
    settings = settings.model_copy(update={"llm_provider": "groq", "llm_key_mode": "byok"})

    @contextlib.asynccontextmanager
    async def factory():
        yield services

    app = create_app(settings, services_factory=factory)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            r = await c.post("/v1/complaints", json=COMPLAINT, headers=h("k-intake"))
            assert r.status_code == 401 and "X-Groq-Api-Key" in r.json()["detail"]
            r = await c.post("/v1/complaints", json=COMPLAINT, headers={**h("k-intake"), "X-Groq-Api-Key": "nope"})
            assert r.status_code == 400
            monkeypatch.setattr(
                "app.agent.llm.validate_groq_key", lambda key, model: "Groq rejected this key. Check it."
            )
            r = await c.post("/v1/complaints", json=COMPLAINT, headers={**h("k-intake"), "X-Groq-Api-Key": "gsk_bad"})
            assert r.status_code == 401 and "rejected" in r.json()["detail"]
            assert "gsk_bad" not in r.text


async def test_integrations_endpoint(client):
    r = await client.get("/v1/integrations", headers=h("k-admin"))
    assert r.json()["adapters"]["crm"] == "MockCRMAdapter"
    assert (await client.get("/v1/integrations", headers=h("k-agent"))).status_code == 403
