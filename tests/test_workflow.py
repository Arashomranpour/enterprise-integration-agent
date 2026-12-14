"""End-to-end workflow behaviour through the engine (no HTTP)."""

from __future__ import annotations

import pytest

from app.adapters.base import TransientError, ValidationFailed
from app.agent.llm import HeuristicReasoner, ProposalDraft
from app.permissions import PermissionDenied


async def submit(svc, email, subject, body, **extra):
    run = await svc.runs.create(
        {"customer_email": email, "subject": subject, "body": body, "channel": "web", **extra}, created_by="test"
    )
    await svc.engine.start(run.id)
    return run.id


def decision(approved=True, role="supervisor", **kw):
    return {"approved": approved, "approver_id": f"{role}-user", "approver_role": role, "comment": None, **kw}


async def events(svc, run_id):
    return [e.event_type for e in await svc.audit.events(run_id)]


async def test_damaged_item_happy_path(services, adapters):
    svc = services
    run_id = await submit(
        svc,
        "maria.lopez@example.com",
        "Blender arrived broken",
        "My order ORD-5001 arrived with a cracked jug. Please help.",
    )
    run = await svc.runs.get(run_id)
    assert run.status == "awaiting_approval"
    state = (await svc.engine.state(run_id))["values"]
    assert state["triage"]["category"] == "damaged"
    assert state["proposal"]["action"] == "replacement"  # in stock, policy prefers replacement
    approval = (await svc.runs.list_approvals())[0]
    assert approval.required_role == "supervisor"  # $129.99 > support-agent limit

    final = await svc.engine.resume(run_id, decision(option_index=0))
    assert final["values"]["outcome"] == "resolved"
    run = await svc.runs.get(run_id)
    assert run.status == "completed"

    ticket = await adapters.ticketing.get_ticket(state["ticket_id"])
    assert ticket.status == "resolved" and ticket.customer_id == "CUST-1001" and ticket.order_id == "ORD-5001"
    assert (await adapters.erp.check_stock("SKU-BLND-01")).available == 11
    assert {e["system"] for e in final["values"]["executed"]} == {"erp", "email", "ticketing", "crm"}

    types = await events(svc, run_id)
    for expected in (
        "workflow.started",
        "triage.completed",
        "policy.evaluated",
        "resolution.proposed",
        "approval.requested",
        "tool.called",
        "workflow.completed",
    ):
        assert expected in types
    assert (await svc.audit.verify(run_id))["valid"]


async def test_approver_can_pick_refund_instead(services, adapters):
    run_id = await submit(
        services, "maria.lopez@example.com", "Broken blender", "ORD-5001 is damaged, I'd rather have my money back."
    )
    alts = (await services.engine.state(run_id))["values"]["proposal"]["alternatives"]
    refund_idx = next(i for i, a in enumerate(alts) if a["action"] == "refund")
    final = await services.engine.resume(run_id, decision(option_index=refund_idx))
    assert final["values"]["executed"][0]["action"] == "refund"
    assert (await adapters.erp.get_order("ORD-5001")).refunded_amount == 129.99


async def test_out_of_stock_offers_refund_only(services):
    run_id = await submit(
        services, "maria.lopez@example.com", "Kettle cracked", "The glass kettle from ORD-5007 arrived cracked."
    )
    p = (await services.engine.state(run_id))["values"]["proposal"]
    assert [a["action"] for a in p["alternatives"]] == ["refund"]


async def test_rejection_hands_ticket_to_human(services, adapters):
    run_id = await submit(services, "james.chen@example.com", "Wrong size", "You sent me the wrong size for ORD-5002.")
    final = await services.engine.resume(
        run_id, decision(approved=False, role="support_agent", comment="call the customer first")
    )
    assert final["values"]["outcome"] == "rejected"
    assert (await services.runs.get(run_id)).status == "rejected"
    ticket = await adapters.ticketing.get_ticket(final["values"]["ticket_id"])
    assert ticket.status == "needs_human"
    assert (await adapters.erp.get_order("ORD-5002")).refunded_amount == 0


@pytest.mark.parametrize(
    ("email", "body", "reason_part"),
    [
        ("lena.novak@example.com", "My mug set ORD-5006 arrived broken.", "suspended"),
        ("tom.becker@example.com", "Headphones ORD-5005 arrived damaged.", "complaints in the last 90 days"),
        ("james.chen@example.com", "The lamp ORD-5004 arrived broken.", "no goodwill"),
        ("nobody@example.com", "My order ORD-5001 arrived broken.", "no customer"),
        ("maria.lopez@example.com", "Order ORD-5002 arrived broken.", "does not belong"),
        ("maria.lopez@example.com", "I was charged twice for ORD-5001.", "handled by a person"),
    ],
)
async def test_escalations(services, adapters, email, body, reason_part):
    run_id = await submit(services, email, "Problem with my order", body)
    run = await services.runs.get(run_id)
    assert run.status == "escalated"
    types = await events(services, run_id)
    escalated = [e for e in await services.audit.events(run_id) if e.event_type == "workflow.escalated"][0]
    assert reason_part in escalated.data["reason"]
    assert "approval.requested" not in types
    assert not await services.runs.list_approvals()


async def test_late_delivery_partial_refund_for_platinum(services, adapters):
    run_id = await submit(
        services,
        "aisha.rahman@example.com",
        "Where is my desk?",
        "My order ORD-5003 still hasn't arrived after more than two weeks.",
    )
    p = (await services.engine.state(run_id))["values"]["proposal"]
    assert p["action"] == "partial_refund" and p["amount"] == pytest.approx(209.60)  # 20% of 1048
    final = await services.engine.resume(run_id, decision())
    assert (await adapters.erp.get_order("ORD-5003")).refunded_amount == pytest.approx(209.60)
    assert final["values"]["outcome"] == "resolved"


async def test_order_inferred_when_missing(services):
    run_id = await submit(
        services, "james.chen@example.com", "Wrong item", "I received the wrong item in my last delivery."
    )
    state = (await services.engine.state(run_id))["values"]
    assert state["order"]["id"] == "ORD-5002"
    assert "order.inferred" in await events(services, run_id)


async def test_transient_failures_are_retried(services, adapters, monkeypatch):
    calls = {"n": 0}
    real = adapters.crm.find_customer_by_email

    async def flaky(email):
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientError("crm", "503 from CRM")
        return await real(email)

    services.engine.gateway.tools["crm.find_customer_by_email"] = services.engine.gateway.tools[
        "crm.find_customer_by_email"
    ].__class__("crm.find_customer_by_email", "crm:read", flaky)
    run_id = await submit(services, "maria.lopez@example.com", "Broken", "ORD-5001 arrived broken.")
    assert (await services.runs.get(run_id)).status == "awaiting_approval"
    call = [
        e
        for e in await services.audit.events(run_id)
        if e.event_type == "tool.called" and e.data["tool"] == "crm.find_customer_by_email"
    ][0]
    assert call.data["attempts"] == 3


async def test_permanent_failure_after_approval_escalates(services, adapters):
    run_id = await submit(services, "maria.lopez@example.com", "Broken", "ORD-5001 arrived broken.")
    gw = services.engine.gateway

    async def refuse(**_):
        raise ValidationFailed("erp", "payment processor declined the refund")

    spec = gw.tools["erp.create_replacement"]
    gw.tools["erp.create_replacement"] = spec.__class__(spec.name, spec.scope, refuse, True)
    final = await services.engine.resume(run_id, decision())
    assert final["values"]["outcome"] == "escalated"
    assert (await services.runs.get(run_id)).status == "escalated"
    assert "tool.failed" in await events(services, run_id)


async def test_resume_twice_does_not_double_refund(services, adapters):
    run_id = await submit(services, "james.chen@example.com", "Wrong size", "Wrong size sent for ORD-5002.")
    alts = (await services.engine.state(run_id))["values"]["proposal"]["alternatives"]
    idx = next(i for i, a in enumerate(alts) if a["action"] == "refund")
    await services.engine.resume(run_id, decision(option_index=idx))
    await services.engine.resume(run_id, decision(option_index=idx))  # e.g. duplicate job delivery
    assert (await adapters.erp.get_order("ORD-5002")).refunded_amount == 89.00


async def test_crash_mid_execution_then_retry_is_safe(services, adapters):
    """Refund succeeds, email system is down: job fails, the retry replays the refund idempotently."""
    run_id = await submit(services, "james.chen@example.com", "Wrong size", "Wrong size sent for ORD-5002.")
    alts = (await services.engine.state(run_id))["values"]["proposal"]["alternatives"]
    idx = next(i for i, a in enumerate(alts) if a["action"] == "refund")
    gw = services.engine.gateway
    good = gw.tools["email.send_email"]

    async def down(**_):
        raise TransientError("email", "SMTP relay unavailable")

    gw.tools["email.send_email"] = good.__class__(good.name, good.scope, down, True)
    with pytest.raises(TransientError):
        await services.engine.resume(run_id, decision(option_index=idx))
    gw.tools["email.send_email"] = good
    final = await services.engine.resume(run_id, decision(option_index=idx))
    assert final["values"]["outcome"] == "resolved"
    assert (await adapters.erp.get_order("ORD-5002")).refunded_amount == 89.00


async def test_agent_cannot_refund_without_grant(services):
    from app.permissions import AGENT

    with pytest.raises(PermissionDenied):
        await services.engine.gateway.call(
            "run_x",
            "erp.issue_refund",
            {"order_id": "ORD-5001", "amount": 10, "reason": "x", "idempotency_key": "x"},
            actor=AGENT,
        )
    assert "tool.denied" in await events(services, "run_x")


async def test_grant_caps_amount(services):
    from app.permissions import AGENT, ActionGrant

    grant = ActionGrant("apr_1", "sup", "refund", max_amount=20.0, order_id="ORD-5001")
    with pytest.raises(PermissionDenied):
        await services.engine.gateway.call(
            "run_y",
            "erp.issue_refund",
            {"order_id": "ORD-5001", "amount": 50, "reason": "x", "idempotency_key": "y"},
            actor=AGENT,
            grant=grant,
        )
    with pytest.raises(PermissionDenied):  # grant is for a different order
        await services.engine.gateway.call(
            "run_y",
            "erp.issue_refund",
            {"order_id": "ORD-5002", "amount": 5, "reason": "x", "idempotency_key": "z"},
            actor=AGENT,
            grant=grant,
        )


class _RogueReasoner(HeuristicReasoner):
    """A model that picks an out-of-range option and promises money the policy didn't allow."""

    name = "rogue"

    async def propose(self, *args, **kwargs):
        return ProposalDraft(
            option_index=7,
            rationale="whatever",
            customer_message="Dear Maria, we've refunded you $500.00 and added a $50 voucher!",
        )


async def test_guardrails_override_bad_model_output(services):
    run = await services.runs.create(
        {
            "customer_email": "maria.lopez@example.com",
            "subject": "Broken",
            "body": "ORD-5001 arrived broken.",
            "channel": "web",
        },
        created_by="t",
    )
    await services.engine.start(run.id, _RogueReasoner())
    p = (await services.engine.state(run.id))["values"]["proposal"]
    assert p["option_index"] == 0 and "$500" not in p["customer_message"]
    override = [e for e in await services.audit.events(run.id) if e.event_type == "guardrail.override"][0]
    assert len(override.data["overrides"]) == 2


class _BrokenReasoner(HeuristicReasoner):
    name = "broken"

    async def triage(self, subject, body):
        raise RuntimeError("model unavailable")


async def test_llm_outage_falls_back(services):
    run = await services.runs.create(
        {
            "customer_email": "maria.lopez@example.com",
            "subject": "Broken",
            "body": "ORD-5001 arrived broken.",
            "channel": "web",
        },
        created_by="t",
    )
    await services.engine.start(run.id, _BrokenReasoner())
    assert (await services.runs.get(run.id)).status == "awaiting_approval"
    assert "llm.fallback" in await events(services, run.id)


async def test_audit_tampering_is_detected(services):
    from sqlalchemy import update

    from app.db import AuditEvent

    run_id = await submit(services, "maria.lopez@example.com", "Broken", "ORD-5001 arrived broken.")
    assert (await services.audit.verify(run_id))["valid"]
    async with services.db.session() as s, s.begin():
        await s.execute(
            update(AuditEvent).where(AuditEvent.run_id == run_id, AuditEvent.seq == 3).values(data={"edited": True})
        )
    result = await services.audit.verify(run_id)
    assert result == {"valid": False, "events": result["events"], "broken_at_seq": 3}
